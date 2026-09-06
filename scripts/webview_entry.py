import sys


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--apply-update":
        from catgirl.update_helper import main

        raise SystemExit(main(sys.argv[2]))
    from catgirl.desktop import main

    raise SystemExit(main())
