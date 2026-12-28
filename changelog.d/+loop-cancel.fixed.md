On Python 3.11, stopping Workgang's scheduler loop could be ignored when it came just as the loop woke, so shutdown could hang.
