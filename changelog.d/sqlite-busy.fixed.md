A busy database shared by several Workgang processes is retried more patiently, with jitter, so writers that collided don't collide again; seen on Windows as an occasional "database is locked".
