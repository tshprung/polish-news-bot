import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import database
import daily_translation as pipeline
from api_usage import chat_completion
from collection import deferred_translation_enabled
from editorial import shortlist_all_candidates


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(database, 'DB_PATH', tmp_path/'news.db')
    monkeypatch.setenv('NEWS_SELECT_BEFORE_TRANSLATE', '1')
    monkeypatch.setenv('NEWS_TELEGRAM_ALERTS_ENABLED', '0')
    monkeypatch.setenv('EMAIL_DIGEST_ENABLED', 'false')
    monkeypatch.setenv('NEWS_DAILY_TRANSLATION_LIMIT', '16')
    connection = database.init_db()
    yield connection
    connection.close()


def seed(conn, count=20):
    for i in range(count):
        database.store_email_digest_item(conn, {'id': str(i), 'title': 'Sejm uchwalił ustawę '+str(i),
            'link': 'https://example.test/'+str(i), 'source': 'News', 'summary': 'Oryginalny polski opis '+str(i),
            'sort_key': datetime.now(timezone.utc)}, '')
    conn.commit()
    return database.get_unsent_telegram_digest_items(conn)


@pytest.fixture
def stages(monkeypatch):
    select = MagicMock(side_effect=lambda client, items, limit, history: items[:limit])
    def translate(client, session, timeout, article):
        article['source_text'] = 'Oryginalne polskie fakty do weryfikacji.'
        return 'הסיים אישר חוק חדש שישפיע על תושבי פולין.', None
    translate = MagicMock(side_effect=translate)
    monkeypatch.setattr(pipeline, 'shortlist_all_candidates', select)
    monkeypatch.setattr(pipeline, 'summarize_in_hebrew', translate)
    monkeypatch.setattr(pipeline, 'repeated_story_id', lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, 'edit_hebrew_items', lambda client, items: items)
    return translate


def test_ingestion_collects_hundreds_without_model_calls(conn, monkeypatch):
    import main
    articles = [{'id': str(i), 'title': 'Sejm uchwalił nową ustawę '+str(i), 'summary': 'Polski opis '+str(i),
                 'source': 'News', 'link': 'https://example.test/'+str(i),
                 'sort_key': datetime.now(timezone.utc)} for i in range(240)]
    monkeypatch.setattr(main, 'get_new_articles', lambda db: articles)
    client = MagicMock(side_effect=AssertionError('Collection must not use AI'))
    monkeypatch.setattr(main, 'openai_client', client)
    monkeypatch.setattr(main, 'summarize_in_hebrew', client)
    main.run_ingestion()
    items = database.get_unsent_telegram_digest_items(conn)
    assert len(items) == 240 and all(not item['summary_he'] for item in items)
    assert all(item['rss_summary'].startswith('Polski opis') for item in items)
    client.assert_not_called()


def test_translate_only_eight_and_reuse_cache_on_send_retry(conn, stages):
    items = seed(conn)
    result = pipeline.prepare_shortlisted_items(conn, None, None, None, items, 8, persist=True)
    assert len(result) == 8 and stages.call_count == 8
    assert conn.execute('SELECT count(*) FROM digest_translation_attempts').fetchone()[0] == 8
    assert conn.execute("SELECT count(*) FROM email_digest_items WHERE summary_he!=''").fetchone()[0] == 8
    pipeline.prepare_shortlisted_items(conn, None, None, None,
        database.get_unsent_telegram_digest_items(conn), 8, persist=True)
    assert stages.call_count == 8
    assert conn.execute("SELECT count(*) FROM email_digest_items WHERE telegram_digest_status='sent'").fetchone()[0] == 0


def test_preview_does_not_claim_or_cache_translations(conn, stages):
    result = pipeline.prepare_shortlisted_items(conn, None, None, None, seed(conn), 8)
    assert len(result) == 8 and stages.call_count == 8
    assert conn.execute('SELECT count(*) FROM digest_translation_attempts').fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM email_digest_items WHERE summary_he!=''").fetchone()[0] == 0


def test_technical_failures_respect_daily_allowance_across_restarts(conn, stages):
    stages.side_effect = lambda *a: (None, 'mixed-script formatting after retry')
    items = seed(conn, 40)
    for _ in range(2):
        assert pipeline.prepare_shortlisted_items(conn, None, None, None, items, 8, persist=True) == []
    assert stages.call_count == 16
    assert conn.execute('SELECT count(*) FROM digest_translation_attempts').fetchone()[0] == 16
    assert all(not item['summary_he'] for item in database.get_unsent_telegram_digest_items(conn))


def test_review_failure_refills_from_reserves(conn, stages, monkeypatch):
    calls = []
    def review(client, items):
        calls.append(len(items))
        return items[2:] if len(calls) == 1 else items
    monkeypatch.setattr(pipeline, 'edit_hebrew_items', review)
    result = pipeline.prepare_shortlisted_items(conn, None, None, None, seed(conn), 8, persist=True)
    assert len(result) == 8 and stages.call_count == 10 and calls == [8, 2]


def test_editorial_filter_of_verified_drafts_uses_reserves_without_forcing_filler(conn, stages, monkeypatch):
    calls = []
    approved = []
    def select(client, items, limit, history):
        calls.append(len(items))
        if len(calls) == 2:
            approved.extend(items[:6])
            return approved
        if len(calls) == 3:
            assert history == approved
            assert limit == 2 and not any(item in approved for item in items)
        return items[:limit]
    monkeypatch.setattr(pipeline,'shortlist_all_candidates',select)
    result=pipeline.prepare_shortlisted_items(conn,None,None,None,seed(conn),8,persist=True)
    assert len(result)==8 and stages.call_count==10
    assert calls == [20, 8, 2]


def test_bad_review_batch_does_not_discard_previously_verified_stories(conn, stages, monkeypatch):
    calls = []
    def review(client, items):
        calls.append(len(items))
        if len(calls)==1:
            return items[:6]
        if len(calls) in (2,3):
            raise ValueError('malformed model response')
        return items
    monkeypatch.setattr(pipeline, 'edit_hebrew_items', review)
    result = pipeline.prepare_shortlisted_items(conn, None, None, None, seed(conn), 8, persist=True)
    assert len(result)==8 and stages.call_count==12 and calls==[8,2,2,2]


def test_source_editor_accepts_exact_numeric_ids():
    from hebrew_editor import edit_hebrew_items
    client=MagicMock()
    response=client.chat.completions.create.return_value.choices[0]
    response.finish_reason='stop'
    response.message.content=json.dumps({'items':[{'id':123,'summary_he':'הסיים אישר חוק חדש שישפיע על תושבי פולין.'}]},ensure_ascii=False)
    item={'id':123,'title':'Sejm uchwalił ustawę','summary_he':'הסיים אישר חוק חדש שישפיע על תושבי פולין.'}
    assert edit_hebrew_items(client,[item])[0]['id']==123


def test_semantic_duplicate_is_not_published_and_reserve_is_used(conn, stages, monkeypatch):
    monkeypatch.setattr(pipeline, 'repeated_story_id', lambda db, client, article, summary, **kw:
                        99 if article['id']=='19' else None)
    result = pipeline.prepare_shortlisted_items(conn, None, None, None, seed(conn), 8, persist=True)
    assert len(result) == 8 and stages.call_count == 9
    assert conn.execute('SELECT telegram_digest_status FROM email_digest_items WHERE article_id=?', ('19',)).fetchone()[0] == 'rejected'


def test_every_candidate_is_screened_even_beyond_top_sixty(monkeypatch):
    seen = set()
    final_sizes=[]
    def select(client, items, limit, **kwargs):
        seen.update(item['id'] for item in items)
        if kwargs.get('model'):
            final_sizes.append(len(items))
        return sorted(items, key=lambda item: item['id'], reverse=True)[:limit]
    monkeypatch.setattr('editorial.select_editorial_items', select)
    items = [{'id': i} for i in range(240)]
    result = shortlist_all_candidates(None, items, 16, [])
    assert seen == set(range(240)) and result[0]['id'] == 239 and len(result) == 16
    assert final_sizes==[64]


def test_selection_accepts_exact_numeric_ids_without_wasting_a_retry():
    from editorial import select_editorial_items
    client = MagicMock()
    client.chat.completions.create.return_value.choices[0].finish_reason = 'stop'
    client.chat.completions.create.return_value.choices[0].message.content = '{"selected_ids":[123]}'
    item = {'id':123,'title':'Sejm uchwalił ustawę','summary_he':''}
    assert select_editorial_items(client, [item], 8) == [item]
    assert client.chat.completions.create.call_count == 1


def test_repeated_valid_selection_ids_do_not_duplicate_stories_or_abort():
    from editorial import select_editorial_items
    client=MagicMock()
    response=client.chat.completions.create.return_value.choices[0]
    response.finish_reason='stop'
    response.message.content='{"selected_ids":[123,123]}'
    item={'id':123,'title':'Sejm','summary_he':''}
    assert select_editorial_items(client,[item],8)==[item]
    assert client.chat.completions.create.call_count==1


def test_selection_retries_malformed_json_once():
    from editorial import select_editorial_items
    client = MagicMock()
    client.chat.completions.create.return_value.choices[0].finish_reason = 'stop'
    client.chat.completions.create.return_value.choices[0].message.content = '{broken'
    with pytest.raises(ValueError):
        select_editorial_items(client, [{'id':123,'title':'test','summary_he':''}], 8)
    assert client.chat.completions.create.call_count == 2


def test_deferred_novelty_uses_delivered_history_and_excludes_itself(conn):
    import story_memory
    seed(conn, 2)
    client = MagicMock()
    assert story_memory.repeated_story_id(conn, client, {'id':'0','title':'test'}, 'סיכום', delivered_only=True) is None
    client.chat.completions.create.assert_not_called()
    assert {x['article_id'] for x in database.get_recent_story_items(conn)} == {'0','1'}


def test_duplicate_check_includes_other_finalists_before_delivery(conn):
    from story_memory import repeated_story_id
    client=MagicMock()
    client.chat.completions.create.return_value.choices[0].finish_reason='stop'
    client.chat.completions.create.return_value.choices[0].message.content='{"duplicate_id":42}'
    previous={'id':42,'article_id':'other-outlet','title':'Nowa ustawa','summary_he':'הסיים אישר חוק חדש בפולין.'}
    assert repeated_story_id(conn,client,{'id':'new-outlet','title':'Uchwalono ustawę'},
        'הסיים אישר את החוק בפולין.',delivered_only=True,additional_items=[previous])==42


def test_claims_expire_by_day_and_budget_is_atomic(conn):
    yesterday = (datetime.now(timezone.utc)-timedelta(days=1)).date().isoformat()
    today = datetime.now(timezone.utc).date().isoformat()
    assert pipeline.claim_translation(conn, yesterday, 'x', 1)
    assert pipeline.claim_translation(conn, today, 'x', 1)
    assert not pipeline.claim_translation(conn, today, 'x', 1)
    assert not pipeline.claim_translation(conn, today, 'y', 1)


@pytest.mark.parametrize('key,value', [('NEWS_TELEGRAM_ALERTS_ENABLED','1'),('EMAIL_DIGEST_ENABLED','true'),('NEWS_SELECT_BEFORE_TRANSLATE','0')])
def test_optional_legacy_modes_are_preserved(conn, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert not deferred_translation_enabled()


def test_usage_records_provider_counts_without_article_text(caplog):
    client = MagicMock()
    client.chat.completions.create.return_value.usage = SimpleNamespace(
        prompt_tokens=1000,completion_tokens=200,prompt_tokens_details=SimpleNamespace(cached_tokens=500))
    with caplog.at_level('INFO'):
        chat_completion(client, stage='selection', model='test-model', messages=[{'content':'private article text'}])
    assert 'input_tokens=1000 cached_input_tokens=500 output_tokens=200' in caplog.text
    assert 'private article text' not in caplog.text


def test_new_pipeline_delivery_retry_reuses_translation_and_sends_once(conn, stages, monkeypatch):
    import telegram_digest
    seed(conn)
    sender = MagicMock(side_effect=RuntimeError('Telegram unavailable'))
    monkeypatch.setattr(telegram_digest, 'send_to_telegram', sender)
    with pytest.raises(RuntimeError):
        telegram_digest.send_daily_telegram_digest(conn, None, None, None)
    assert stages.call_count == 8
    sender.side_effect = None
    assert telegram_digest.send_daily_telegram_digest(conn, None, None, None)
    assert stages.call_count == 8
    assert not telegram_digest.send_daily_telegram_digest(conn, None, None, None)
    assert sender.call_count == 2  # failed attempt, then one successful message
    assert conn.execute("SELECT count(*) FROM email_digest_items WHERE telegram_digest_status='sent'").fetchone()[0] == 8
