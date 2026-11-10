"""Translate a bounded shortlist, retaining the original source and delivery checks."""
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from article_fetch import fetch_article_body
from database import get_recent_story_items
from editorial import shortlist_all_candidates
from hebrew_editor import edit_hebrew_items
from retry_queue import is_translation_failure
from story_memory import repeated_story_id
from summarize import summarize_in_hebrew

log = logging.getLogger(__name__)


def translation_limit():
    try:
        return max(10, min(20, int(os.environ.get('NEWS_DAILY_TRANSLATION_LIMIT', '16'))))
    except ValueError:
        return 16


def claim_translation(conn, day, article_id, cap):
    """Persist the allowance before calling the API, including failed calls/restarts."""
    cursor = conn.execute(
        'INSERT OR IGNORE INTO digest_translation_attempts(local_date,article_id) '
        'SELECT ?,? WHERE (SELECT count(*) FROM digest_translation_attempts WHERE local_date=?) < ?',
        (day, article_id, day, cap))
    conn.commit()
    return bool(cursor.rowcount)


def prepare_shortlisted_items(conn, client, session, timeout, items, limit, persist=False):
    day = datetime.now(ZoneInfo('Europe/Warsaw')).date().isoformat()
    attempted = {row[0] for row in conn.execute(
        'SELECT article_id FROM digest_translation_attempts WHERE local_date=?', (day,))}
    cap = translation_limit()
    available = max(0, cap - len(attempted))
    eligible = [item for item in items if item['summary_he'] or (available and item['article_id'] not in attempted)]
    history = get_recent_story_items(conn, delivered_only=True)
    selected = shortlist_all_candidates(client, eligible, max(limit, cap), history)
    selected_count = len(selected)
    accepted, translations, needs_final_selection = [], 0, False
    while selected and len(accepted) < limit:
        # Verify the leading stories first; use reserves only to replace failures.
        batch, selected = selected[:limit-len(accepted)], selected[limit-len(accepted):]
        sourced = []
        for original in batch:
            item = dict(original)
            if not item['summary_he']:
                if translations >= available:
                    continue
                if persist and not claim_translation(conn, day, item['article_id'], cap):
                    continue
                translations += 1
                article = {'id': item['article_id'], 'title': item['title'], 'link': item['url'],
                           'source': item['source'], 'summary': item.get('rss_summary', ''), 'date': item.get('published_at', '')}
                try:
                    summary, reason = summarize_in_hebrew(client, session, timeout, article)
                    if not summary:
                        if persist and not is_translation_failure(reason):
                            conn.execute("UPDATE email_digest_items SET telegram_digest_status='rejected' WHERE id=?", (item['id'],))
                            conn.commit()
                        log.info('Shortlisted translation skipped (%s): %s', reason, item['id'])
                        continue
                    if repeated_story_id(conn, client, article, summary, delivered_only=True,
                                         additional_items=accepted+sourced) is not None:
                        if persist:
                            conn.execute("UPDATE email_digest_items SET telegram_digest_status='rejected' WHERE id=?", (item['id'],))
                            conn.commit()
                        continue
                    item.update(summary_he=summary, source_text=article.get('source_text', ''))
                    if persist:
                        conn.execute('UPDATE email_digest_items SET summary_he=?,source_text=? WHERE id=?',
                                     (summary, item['source_text'], item['id']))
                        conn.commit()
                except Exception:
                    log.exception('Shortlisted translation failed; item %s remains pending', item['id'])
                    continue
            if not item.get('source_text'):
                body = fetch_article_body(session, item['url'], timeout)
                if body:
                    item['source_text'] = (item['title'] + '. ' + body)[:8000]
            if item.get('source_text'):
                sourced.append(item)
        if sourced:
            for attempt in range(2):
                try:
                    verified = edit_hebrew_items(client, sourced)
                    accepted.extend(verified)
                    needs_final_selection = needs_final_selection or bool(verified)
                    break
                except (ValueError, TypeError):
                    log.warning('Invalid Hebrew review batch (attempt %d); retaining verified items and using reserves', attempt+1)
        if len(accepted) >= limit:
            accepted = shortlist_all_candidates(client, accepted, limit, history)
            needs_final_selection = False
    if accepted and needs_final_selection:
        accepted = shortlist_all_candidates(client, accepted, limit, history)
    log.info('Daily translation shortlist: candidates=%d shortlisted=%d translated=%d verified=%d persist=%s',
             len(items), selected_count, translations, len(accepted), persist)
    return accepted[:limit]
