"""Раз в неделю: новые компании для companies.txt (карьерные страницы Greenhouse, Lever, Ashby, SmartRecruiters,
Запуск из cron, systemd и бота; логика — aa/discovery/companies.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aa.core import load_env, setup_logging  # noqa: E402
from aa.discovery.companies import main  # noqa: E402

if __name__ == "__main__":
    load_env()
    setup_logging("discover")
    main()
