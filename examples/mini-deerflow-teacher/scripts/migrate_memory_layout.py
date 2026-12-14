"""停服后迁移旧 DeerMem 目录到现有 userid/memory；默认 dry-run，不输出正文。"""

import argparse
import json
from mini_deerflow.memory.layout_migration import migrate_layout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        required=True,
        help="实际 memory.backend_config.storage_path，空配置用工作根",
    )
    parser.add_argument(
        "--user-id", required=True, help="原始可信用户 ID，不是哈希目录名"
    )
    parser.add_argument("--apply", action="store_true")
    options = parser.parse_args()
    print(
        json.dumps(
            migrate_layout(options.root, options.user_id, apply=options.apply),
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
