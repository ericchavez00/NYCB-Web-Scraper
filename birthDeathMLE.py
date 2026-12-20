'''
The plan:
1) Query db for all records associated with a station
2) Clean data (ensure no big gaps, rebalancing events, etc.)
3) For each record pair, compute time step and bike inventory change
    -Resolve dock/bike counters updating at different times (maybe only look at bike number for now)
    -Handle records which cross over 15 minute interval boundaries
4) Define function which computes log likelihood (sum log of matrix exponential for each record), lambda parameters are input
    -Can define function in terms of log-parameters to avoid non-negativity constraints
    -Can cache matrix exponentials to reduce redundant computation
    -Can add regularization terms to ensure model smoothness (minimize differences between lambdas in successive time blocks, etc.)
5) Use scipy to minimize log likelihood function
6) Validate model
    -Compare predictive distribution from model to actual inventory levels in validation dataset, calculate score
        -Predictive log likelihood
        -Residual MSE
        -MAE
7) With fitted model parameters and initial inventory level calculate UDF of station
8) Fine tune model
    -Go hierarchical bayesian with more features
        -Distance from subway, weather, weekday vs weekend 
    -Only changes if it actually increases model validation score
9) Repeat for larger clusters of stations, try varying the capacities to see if it reduces UDF
'''
import scipy 
import numpy as np
import pandas as pd
import sqlite3 
from collections import defaultdict

def extractData(dbPath, stationId):
    '''
    Extracts bike station records for the specified station and reassembles them into a pandas dataframe
    Computes breakpoints where time gap between data is large along with the 15 minute time window each record lands in
    '''
    with sqlite3.connect(dbPath) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        selectStatement = '''SELECT * FROM records WHERE station_id=?'''
        cursor.execute(selectStatement, (stationId,))
        extractedData = cursor.fetchall()
    docks = []
    bikes = []
    time = [] 
    disabledDocks = []
    for i in range(len(extractedData)):
        docks.append(extractedData[i]['num_docks_available'])
        bikes.append(extractedData[i]['num_bikes_available'])
        time.append(extractedData[i]['last_reported'])
        disabledDocks.append(extractedData[i]['num_docks_disabled'])
    df = pd.DataFrame({
        'Available Docks': docks, 
        'Available Bikes': bikes,
        'Timestamp': time,
        'Disabled Docks': disabledDocks
    })
    ts = pd.to_datetime(df["Timestamp"], unit="s", utc=True)
    df["Time Window"] = ts.dt.hour * 4 + ts.dt.minute // 15
    #Define break points
    tol = 600
    breakPoints = []
    for i in range(len(time)-1):
        if time[i+1] - time[i] > tol:
            breakPoints.append(i+1)
    df['Breakpoint'] = df.index.isin(breakPoints)
    return df


def removeAsyncUpdates(df):
    '''
    Scans extracted data for asynchronous dock/bike count updates and removes them
    '''
    asyncReturns = []
    asyncRentals = []
    docks = df['Available Docks']
    bikes = df['Available Bikes']
    for i in range(len(df['Timestamp'])-1):
        if docks[i+1]-docks[i] == 1 and bikes[i+1] == bikes[i]:
            asyncRentals.append(i)
        if docks[i+1]-docks[i] == -1 and bikes[i] == bikes[i+1]:
            asyncReturns.append(i)
    asyncRentals = [i+1 for i in asyncRentals]
    asyncReturns = [i+1 for i in asyncReturns]

    df.loc[asyncRentals, 'Available Bikes'] -= 1
    df.loc[asyncReturns, 'Available Bikes'] += 1
    #Add effective capacity column to dataframe here after bike counts are finalized
    df['Effective Capacity'] = df['Available Bikes'] + df['Available Docks']

def groupData(df):
    '''
    Once async updates have been removed, group series by effective capacity
    Add next record to current series unless the capacity differs or we hit a timeskip boundary
    '''
    capacityChanged = df["Effective Capacity"].ne(
        df["Effective Capacity"].shift()
    )
    startsGroup = capacityChanged | df["Breakpoint"].fillna(False)
    df["group"] = startsGroup.cumsum()
    groups = [group for _, group in df.groupby("group")]

    return groups

def generator(K, lam_rent, lam_return):
    '''Computes the birth-death generator matrix with capacity K and specified rate parameters'''
    Q = np.zeros((K + 1, K + 1))
    i = np.arange(K)
    Q[i, i + 1] = lam_return  # return: x -> x+1
    Q[i + 1, i] = lam_rent    # rental: x -> x-1
    Q -= np.diag(Q.sum(axis=1))
    return Q

def splitByDay(groups, test_days):
    """Move whole NYC-local days into the test set; cut groups into contiguous runs."""
    train, test = [], []
    for g in groups:
        day = (pd.to_datetime(g["Timestamp"], unit="s", utc=True)
               .dt.tz_convert("America/New_York").dt.date)
        is_test = day.isin(test_days)
        for _, run in g.groupby((is_test != is_test.shift()).cumsum()):
            (test if is_test.loc[run.index[0]] else train).append(run)
    return train, test

def window_negll(log_rates, trans):
    """
    Computes the log likelihood contribution from all data in a specified time window
    trans: {(K, dt): (x0 array, x1 array)} for one window
    """
    rent, ret = np.exp(log_rates)
    ll = 0.0
    for (K, dt), (x0, x1) in trans.items():
        P = scipy.linalg.expm(generator(K, rent, ret) * dt)  # once per distinct (K, dt)
        ll += np.log(np.maximum(P[x0, x1], 1e-300)).sum()
    return -ll
 
 
def fit(groups):
    """Maximum-likelihood hourly rates over all groups. Windows with no data are NaN."""
    by_window = defaultdict(lambda: defaultdict(list))
    for df in groups:
        K = int(df["Effective Capacity"].iloc[0])
        x = df["Available Bikes"].to_numpy()
        w = df["Time Window"].to_numpy()
        dt = np.diff(df["Timestamp"].to_numpy(dtype=float)) / 3600
        for i in range(len(dt)):
            by_window[w[i]][(K, dt[i])].append((x[i], x[i + 1]))
 
    lam_rent, lam_return = np.full(96, np.nan), np.full(96, np.nan)
    for w, pairs in by_window.items():
        trans = {key: np.array(v).T for key, v in pairs.items()}
        res = scipy.optimize.minimize(window_negll, np.zeros(2), args=(trans,), method="Nelder-Mead")
        lam_rent[w], lam_return[w] = np.exp(res.x)
    return lam_rent, lam_return

def validate(groups, lam_rent, lam_return):
    """Predictive log-likelihood, and MSE/MAE of the expected bike count, on held-out groups."""
    ll, resid = 0.0, []
    for df in groups:
        K = int(df["Effective Capacity"].iloc[0])
        x = df["Available Bikes"].to_numpy()
        w = df["Time Window"].to_numpy()
        dt = np.diff(df["Timestamp"].to_numpy(dtype=float)) / 3600
        for i in range(len(dt)):
            if np.isnan(lam_rent[w[i]]):
                continue  # window had no training data
            P = scipy.linalg.expm(generator(K, lam_rent[w[i]], lam_return[w[i]]) * dt[i])
            ll += np.log(max(P[x[i], x[i + 1]], 1e-300))
            resid.append(x[i + 1] - P[x[i]] @ np.arange(K + 1))
    resid = np.array(resid)
    return {"loglik": ll, "n": len(resid), "mse": np.mean(resid**2), "mae": np.mean(np.abs(resid))}

'''
To do:
1) Implement rate matrix calculation ✔️ 
2) Import and process time series data ✔️
    -Compute effective capacity
        -Maybe use disabled dock counts to validate if an asynchronous update happened or not.
    -Group series by effective capacity
3) Initialize optimization parameters ✔️
4) Compute logLL for all time series data across capacity values ✔️
5) Validate ✔️
''' 

if __name__ == '__main__':
    df = extractData('records.db', 'ca5cc034-a95d-446e-8314-6691589886b1')
    removeAsyncUpdates(df)
    groups = groupData(df)
    days = sorted({d for g in groups for d in pd.to_datetime(g["Timestamp"], unit="s", utc=True)
                                            .dt.tz_convert("America/New_York").dt.date})
    #Slice data into whole day bins, validation group gets every fifth day
    trainGroups, testGroups = splitByDay(groups, set(days[4::5]))
    lam_rent, lam_return = fit(trainGroups)
    print(validate(testGroups, lam_rent, lam_return))