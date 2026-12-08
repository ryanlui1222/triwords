"""Manual GitHub Actions worker for TriWords v1.2.

Only runs on workflow_dispatch with a pre-existing, DB-validated job ID.
Each Gemini call covers at most 10 words. Commits each successful batch to Turso.
No cron, no automatic polling, no automatic generation of user drafts.
"""
import argparse
import os
import random
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import db
from fastapi import HTTPException
from app import complete_with_gemini


def local_date():
    return datetime.now(ZoneInfo(os.getenv('APP_TIMEZONE', 'Asia/Hong_Kong'))).date().isoformat()


def process(job_id, pause_seconds=4):
    db.ensure_ready()
    if not db.claim_bulk_job(job_id):
        print('工作不存在、已開始、已完成或已被取消；不會重複執行。', flush=True)
        return 0
    succeeded = 0
    try:
        while True:
            words = db.next_bulk_batch(job_id, 10)
            if not words:
                status=(db.latest_bulk_job() or {}).get('status')
                if status=='cancelling':
                    print(f'工作已取消；此前成功寫入 {succeeded} 詞。', flush=True)
                    return succeeded
                db.set_bulk_job_status(job_id, 'completed')
                print(f'工作完成；本次執行共補全 {succeeded} 詞。', flush=True)
                return succeeded
            expected = [(w['id'], w['language'], w['term']) for w in words]
            completed = None
            for attempt in range(3):
                try:
                    completed = complete_with_gemini(words)
                    break
                except HTTPException as exc:
                    # 429 means quota exhausted; back off by stopping rather than
                    # repeatedly consuming the user's free-tier request allowance.
                    if exc.status_code != 503 or attempt == 2:
                        raise
                    delay = (12 * 2**attempt) + random.uniform(0, 4)
                    print(f'Gemini 503；約 {delay:.0f} 秒後重試同一批（最多10詞）。', flush=True)
                    time.sleep(delay)
            db.save_ai_completed(completed, expected, local_date())
            succeeded += len(expected)
            print(f'已寫入 {len(expected)} 詞；本次執行累計 {succeeded} 詞。', flush=True)
            if pause_seconds:
                time.sleep(pause_seconds)
    except BaseException as exc:
        # Keep an actionable status in Turso even if GitHub marks the run failed.
        message = str(exc.detail if isinstance(exc, HTTPException) else exc)
        db.set_bulk_job_status(job_id, 'failed', message)
        print('大量補全停止；已儲存的批次保留，可從 App 重新提交剩餘詞彙。', file=sys.stderr, flush=True)
        raise
    finally:
        # Cancelling a running job waits for its current ten-word commit to finish.
        db.finish_bulk_cancellation(job_id)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--job-id', required=True)
    parser.add_argument('--pause-seconds', type=float, default=4)
    args = parser.parse_args()
    process(args.job_id, max(0, args.pause_seconds))


if __name__ == '__main__':
    main()
