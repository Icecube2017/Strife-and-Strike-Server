"""Run an sns_ai evaluation inside the DSH sandbox.

The sandbox reports a virtualized PID to the Dart child (dartvm.exe sees a
different pid than the host does), so `psutil.Process(backend_pid).parents()`
inside bridge.py raises NoSuchProcess while only recording cleanup children.
bridge.py is a frozen runtime source for this experiment, so patch the call
instead of editing the file.
"""
import psutil

psutil.Process.parents = lambda self: ()

from sns_ai.evaluate import main  # noqa: E402

main()
