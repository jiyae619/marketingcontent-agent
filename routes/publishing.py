"""Sending approved posts to LinkedIn and Instagram, now or later."""

import hashlib
import time

import feedback_db
import oauth_providers

from .accounts import PUBLISHABLE_PLATFORMS

PUBLISH_POLL_SECONDS = 15


def enqueue(req):
    """POST /api/publish: queue a post. Takes IDs only, never text: what goes out is
    read from the latest approve/edit, so this can change WHETHER and WHEN a post is
    published, never WHAT. Without scheduled_for (unix time) it goes at the next tick."""
    payload = req.read_json()
    platform = (payload.get('platform') or '').lower()
    gen_id = payload.get('generation_id')
    account_id = payload.get('oauth_account_id')
    scheduled_for = payload.get('scheduled_for')
    if platform not in PUBLISHABLE_PLATFORMS:
        req.send_json(400, {'error': f'platform must be one of {PUBLISHABLE_PLATFORMS}'})
        return
    if not isinstance(gen_id, int) or not isinstance(account_id, int):
        req.send_json(400, {'error': 'generation_id and oauth_account_id (int) required'})
        return
    if scheduled_for is not None and not isinstance(scheduled_for, (int, float)):
        req.send_json(400, {'error': 'scheduled_for must be a unix timestamp'})
        return
    try:
        job = feedback_db.enqueue_publish(
            generation_id=gen_id, platform=platform,
            oauth_account_id=account_id, scheduled_for=scheduled_for)
    except ValueError as e:
        req.send_json(400, {'error': str(e)})
        return
    print(f"[publish] queued {platform} gen={gen_id} job={job['id']} "
          f"scheduled_for={scheduled_for or 'now'}")
    req.send_json(200, {'job_id': job['id'], 'content_fingerprint': job['content_fingerprint']})


def cancel(req):
    """POST /api/publish/cancel: only a job that has not started."""
    payload = req.read_json()
    job_id = payload.get('job_id')
    if not isinstance(job_id, int):
        req.send_json(400, {'error': 'job_id (int) required'})
        return
    ok = feedback_db.cancel_publish_job(job_id)
    if not ok:
        req.send_json(409, {'error': 'job is not pending (already running, done, or unknown)'})
        return
    req.send_json(200, {'canceled': job_id})


def log(req):
    """GET /api/publish/log: what happened to one post's publishing."""
    gid = req.query('generation_id')
    if not gid:
        req.send_json(400, {'error': 'generation_id required'})
        return
    try:
        req.send_json(200, {'log': feedback_db.publish_log_for(int(gid))})
    except ValueError:
        req.send_json(400, {'error': 'generation_id must be an integer'})


def run_job(job):
    """One job: claim it, publish through the right provider, record the
    outcome. Every branch — success, a platform rejection, an unexpected
    exception — ends in complete_publish_job, so a job never sits in
    'publishing' forever because of a bug in this function."""
    if not feedback_db.claim_publish_job(job['id']):
        return  # already claimed by another tick or process
    try:
        account = feedback_db.get_oauth_tokens(job['oauth_account_id'])
        if not account:
            raise oauth_providers.OAuthError(
                'the connected account was disconnected before this job ran')
        gen = feedback_db.get_generation(job['generation_id'])
        if not gen:
            raise oauth_providers.OAuthError('the source generation no longer exists')
        text = gen['generated_content']
        # Re-fingerprint what we are ABOUT to send against what was approved at
        # enqueue time. A voice-profile resynthesis or a later edit to the same
        # generation row between enqueue and publish would otherwise let a job
        # publish text nobody approved in this exact form.
        latest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        if latest != job['content_fingerprint']:
            raise oauth_providers.OAuthError(
                'content changed since this was approved for publishing — '
                're-approve and re-queue it')
        if job['platform'] == 'linkedin':
            post_id = oauth_providers.linkedin_publish(
                account['access_token'], account['external_id'], text)
        else:
            # No page_token in this flow — Instagram API with Instagram Login
            # publishes with the same access_token the account connected with.
            post_id = oauth_providers.instagram_publish(
                account['access_token'], account['external_id'], text, image_url=None)
        feedback_db.complete_publish_job(job['id'], remote_post_id=post_id)
        print(f"[publish] {job['platform']} job={job['id']} -> {post_id}")
    except Exception as e:
        feedback_db.complete_publish_job(job['id'], error=str(e))
        print(f"[publish] {job['platform']} job={job['id']} FAILED: {e}")


def scheduler_loop():
    """Runs for the lifetime of the process. Scheduling therefore only works
    while server.py is running — a laptop that sleeps, or a killed process,
    means a scheduled post does not go out at its time. That limit is
    structural to a local-only server and is surfaced in the UI, not hidden
    here."""
    while True:
        try:
            for job in feedback_db.due_publish_jobs():
                run_job(job)
        except Exception as e:
            print(f"[publish] scheduler tick failed: {e}")
        time.sleep(PUBLISH_POLL_SECONDS)
