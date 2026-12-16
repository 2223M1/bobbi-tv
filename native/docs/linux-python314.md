# Kodi 21.3 on Linux x86-64 with CPython 3.14

The optional patch `native/patches/linux-python314-invoker.patch` targets Kodi
`a3a448d26b8d560a65655dab2cd122994dc4e146`. Apply it explicitly to a clean
build tree with `git apply` after checking the base revision. It is outside the
default patch series and the CoreELEC addon update. Do not use it on ARM,
Android, Windows, free-threaded Python or Kodi 22.

Concurrent invokers can take another thread's state from the main interpreter
thread list. A private thread state lets each worker create its own child
interpreter. After ending the child, leave the worker detached.

Before packaging a host build, test cold starts with concurrent directories,
early Back, skin reload, failed scripts, repeated invocations, playback and
shutdown. Check that each invoker finishes and the process exits normally.
The isolated software-rendered test exercised the lifecycle change with a
test adapter. It did not link or certify a complete Kodi build. Rebuild without
this optional patch to roll back.

See the Python documentation on [thread states](https://docs.python.org/3.14/c-api/threads.html)
and [subinterpreters](https://docs.python.org/3.14/c-api/subinterpreters.html).
