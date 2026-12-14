"""Раз в месяц: списки компаний на SmartRecruiters, Workable, Recruitee, Personio и Teamtailor из открытого архива
Запуск из cron, systemd и бота; логика — aa/discovery/ats_cc.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aa.core import load_env, setup_logging  # noqa: E402
from aa.discovery.ats_cc import main  # noqa: E402

if __name__ == "__main__":
    load_env()
    setup_logging("discover")
    main()
