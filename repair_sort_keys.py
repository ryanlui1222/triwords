"""One-off v0.2.5+ index backfill. Run through the manual GitHub Action.

Does NOT remove, merge, mark known, or reschedule any vocabulary word.
"""
import time
import db


def main():
    db.ensure_ready()
    total = 0
    while True:
        count = db.backfill_sort_keys(batch_size=25)
        if not count:
            print(f'排序鍵更新完成，共處理 {total} 個詞彙', flush=True)
            break
        total += count
        print(f'已完成 {total} 個詞彙的排序鍵更新', flush=True)
        time.sleep(0.15)


if __name__ == '__main__':
    main()
