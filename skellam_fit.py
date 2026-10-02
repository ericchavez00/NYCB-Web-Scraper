from time import localtime
import json
from scipy.stats import kstest
import numpy as np
import sqlite3

with sqlite3.connect("records.db") as conn:
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    stationId = 'ca5cc034-a95d-446e-8314-6691589886b1'
    selectStatement = '''SELECT * FROM records WHERE station_id=? AND strftime('%H:%M', datetime(last_reported, 'unixepoch'))
      BETWEEN '16:00' AND '16:15' '''
    cursor.execute(selectStatement, (stationId,))
    extractedData = cursor.fetchall()

def truncateData(extractedData):
    '''Convert whole time series data into lists of uncensored data'''
    uncensoredData = []
    start = 0 
    end = 1
    while start < len(extractedData)-1 and end < len(extractedData):
        startTimestamp = localtime(extractedData[start]['last_reported'])
        endTimestamp = localtime(extractedData[end]['last_reported'])
        #Check if start is in censored region
        if extractedData[start]['num_docks_available'] <= 1 or extractedData[start]['num_bikes_available'] <= 1:
            start += 1 
            end += 1
        #Check if start and end rows are on the same date. Since we know the start is not censored, this marks a valid interval
        elif startTimestamp.tm_mday != endTimestamp.tm_mday:
            uncensoredData.append(extractedData[start:end])
            start = end 
            end += 1
        #Check if end is in censored region. Since we know the start is not censored and the start and end rows are on the same date, this marks a valid interval
        elif extractedData[start]['num_docks_available'] <= 1 or extractedData[start]['num_bikes_available'] <= 1:
            uncensoredData.append(extractedData[start:end+1])
            start = end 
            end += 1 
        else:
            end +=1
    return uncensoredData

def calculateSkellamParams(uncensoredData):
    skellamSamples = []
    for interval in uncensoredData:
        bikeDiff = interval[-1]['num_bikes_available'] - interval[0]['num_bikes_available']
        timeDiff = interval[-1]['last_reported'] - interval[0]['last_reported']
        skellamSamples.append(bikeDiff/timeDiff)
    mean = np.mean(skellamSamples)
    var = np.var(skellamSamples)
    lambda1 = (var+mean)/2 
    lambda2 = (var-mean)/2
    return lambda1, lambda2 

def calculateUDF(returnParam, rentParam):
    '''Run a Monte Carlo simulation using calculated Skellam parameters and 
    return average number of data-censoring events'''
    return
uncensoredData = truncateData(extractedData)
print(calculateSkellamParams(uncensoredData))