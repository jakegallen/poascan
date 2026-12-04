# Joins

Joins are paused on purpose today. There is no date for when they reopen.

When they return, they will come back through a new join transaction. That transaction is being built and is not specified yet. Do not add join-handling code against the current register / join-pow / join-connected paths in anticipation of it.

Until the new transaction is specified, the live pause remains: `GET /api/join-pow` returns 503 with "This endpoint is temporarily paused". That is the pause, not a client error. Retrying will not get through until it lifts.
