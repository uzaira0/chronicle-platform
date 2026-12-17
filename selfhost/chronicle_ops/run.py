"""python3 -m chronicle_ops.run CODE [ARG ...]: what `python3 -c CODE ARG ...` does, with the operator
error screen (chronicle_ops.ui) in place of a traceback for an OSError or ValueError. The launcher's
ops_python sends its inline checks here, so a refused check reads like every other refusal."""
import sys


def main():
    code = sys.argv[1]
    sys.argv = ["-c", *sys.argv[2:]]
    try:
        exec(compile(code, "<chronicle>", "exec"), {"__name__": "__main__"})  # noqa: S102 - the launcher's own code
    except (OSError, ValueError) as error:
        from .ui import report_error
        report_error(error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
