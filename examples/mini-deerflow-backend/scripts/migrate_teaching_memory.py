"""停服后执行：python scripts/migrate_teaching_memory.py --root 工作根 --user-id 真实账号ID。

默认只输出数量和源内容指纹；确认计划后添加 --apply。不会输出记忆正文或凭据。
如使用 backend_config.storage_path 自定义新目录，应同时提供 --storage-path。
"""

import argparse
import json

from mini_deerflow.memory.migration import migrate_user


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--storage-path")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            migrate_user(
                args.root,
                args.user_id,
                apply=args.apply,
                storage_path=args.storage_path,
            ),
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
