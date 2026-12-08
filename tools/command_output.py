"""Keep the failed child command's diagnostic streams in CLI and panel run receipts."""
import logging
import subprocess


class CommandFailure(subprocess.CalledProcessError):
    def __str__(self):
        def display(value):
            if isinstance(value, bytes):
                value = value.decode("utf-8", errors="backslashreplace")
            return value or "<empty>"

        return f"{super().__str__()}\nstdout: {display(self.stdout)}\nstderr: {display(self.stderr)}"


def fail_command(returncode, args, stdout, stderr):
    error = CommandFailure(returncode, args, output=stdout, stderr=stderr)
    logging.getLogger(__name__).error("%s", error)
    raise error


def checked_output(args, **options):
    try:
        return subprocess.check_output(args, stderr=subprocess.PIPE, **options)
    except subprocess.CalledProcessError as error:
        fail_command(error.returncode, error.cmd, error.stdout, error.stderr)
