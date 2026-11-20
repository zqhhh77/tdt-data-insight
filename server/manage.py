import argparse

from .config import Settings
from .tasks.store import Store


def main():
    parser = argparse.ArgumentParser(description="TDT 问数平台维护")
    parser.add_argument("command", choices=["init-db"])
    parser.parse_args()
    store = Store(Settings())
    try:
        store.initialize()
        print("平台数据库初始化完成")
    finally:
        store.engine.dispose()


if __name__ == "__main__":
    main()
