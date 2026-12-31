import sys


if __name__ == "__main__":
    if sys.argv[1:] == ["--reset-password"]:
        import ctypes
        import os

        if not ctypes.windll.kernel32.AttachConsole(-1):
            raise SystemExit(1)
        sys.stdin = sys.__stdin__ = open("CONIN$", encoding="utf-8")
        sys.stdout = sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        from catgirl.auth import reset_password
        from catgirl.config import APPLICATION_ROOT, get_settings

        os.chdir(APPLICATION_ROOT)
        raise SystemExit(reset_password(get_settings().database_path))
    if len(sys.argv) == 3 and sys.argv[1] == "--apply-update":
        from catgirl.update_helper import main

        raise SystemExit(main(sys.argv[2]))
    from catgirl.desktop import main

    raise SystemExit(main())
