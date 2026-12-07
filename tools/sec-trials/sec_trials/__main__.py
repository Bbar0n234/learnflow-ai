import sys


def main() -> int:
    print("подкоманды появятся по мере реализации", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
