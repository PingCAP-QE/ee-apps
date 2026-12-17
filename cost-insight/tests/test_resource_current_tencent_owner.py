"""Real Tencent job barriers: never borrow a successor's generic owner nonce.

Only the source provider is synthetic. These are offline SQLite regressions,
not TiDB, cloud, or independent acceptance evidence.
"""
import logging
import threading
from datetime import UTC, date, datetime

import pytest

from cost_insight.common.config import TencentBillingSettings
from cost_insight.jobs import state_store
from cost_insight.jobs.job_keys import source_job_name
from cost_insight.jobs.sync_tencent_billing_summary import (
    JOB_NAME,
    run_sync_tencent_billing_summary,
)
from test_sync_tencent_billing_summary import ACCOUNT_ID, _engine, _range_job_name


@pytest.mark.parametrize('mode', ['new', 'old'])
@pytest.mark.parametrize('explicit_range', [True, False], ids=['range', 'ordinary-day'])
def test_late_tencent_prefetch_failure_preserves_successor_only_in_new_mode(
    tmp_path, monkeypatch, mode, explicit_range,
):
    engine = _engine('sqlite:///' + str(tmp_path / 'tencent.sqlite'))
    monkeypatch.setenv('COST_RESOURCE_SERVING_MODE', mode)
    day = date(2026, 9, 13)
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    errors = []

    def run(actor):
        def fetch(**kwargs):
            entered[actor].set()
            assert release[actor].wait(10), 'source barrier timeout'
            raise ValueError(f'synthetic provider failure {actor}')
        try:
            run_sync_tencent_billing_summary(
                engine,
                settings=TencentBillingSettings(account_id=ACCOUNT_ID, earliest_bill_day=day, import_lag_days=1),
                **({'bill_day_start': day, 'bill_day_end': day} if explicit_range else {}),
                fetch_page=fetch, fetch_month_summary=lambda **_: pytest.fail('unexpected summary fetch'),
                now=datetime(2026, 9, 14, tzinfo=UTC), sleep=lambda _: None,
            )
        except Exception as exc:
            logging.getLogger(__name__).exception('synthetic Tencent actor failed')
            errors.append((actor, exc))

    first = threading.Thread(target=run, args=(0,))
    second = threading.Thread(target=run, args=(1,))
    name = (_range_job_name(day) if explicit_range else
            source_job_name(JOB_NAME, vendor='tencent', account_id=ACCOUNT_ID))
    first.start()
    try:
        assert entered[0].wait(10)
        second.start()
        assert entered[1].wait(10)
        with engine.connect() as connection:
            before = state_store.get_job_state(connection, name)
            assert before.last_status == 'running'
        release[0].set()
        first.join(10)
        assert not first.is_alive()
        with engine.connect() as connection:
            after = state_store.get_job_state(connection, name)
        assert after.last_status == ('running' if mode == 'new' else 'failed')
        assert after.watermark == before.watermark
        if mode == 'new':
            assert after.watermark[state_store.CURRENT_SOURCE_OWNER]
        assert len(errors) == 1 and errors[0][0] == 0 and isinstance(errors[0][1], ValueError)
    finally:
        release[0].set()
        release[1].set()
        first.join(15)
        if second.ident is not None:
            second.join(15)
        assert not first.is_alive() and not second.is_alive()
        engine.dispose()
