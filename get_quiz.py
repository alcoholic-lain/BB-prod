#!/usr/bin/env python3
"""
ESPRIT Quiz-Only Downloader
============================
Walks a Blackboard Ultra course tree exactly like backup.py's full course
downloader, but only touches quiz/test items — everything else (pages,
folders with no quiz inside, plain file/essay assignments) is skipped.

Why a separate script instead of extending backup.py's assignment path:
  - BB Ultra gives quizzes AND graded assignments the SAME content type
    (resource/x-bb-asmt-test-link), so "is this a quiz" can't be answered
    from content type alone. It's answered by deployedAssessmentType on
    the private content-detail endpoint (see
    fetch_deployed_assessment_type()) — "test" vs "assignment" — checked
    at the top of download_quiz(), which skips anything that resolves to
    "assignment" since backup.py's download_assignment() already handles
    those fully (submissions, instructor attachments, etc.).
  - Quiz content (question text, choices, released correct answers) comes
    from a completely different endpoint family (/assessments/{id}/questions)
    than assignment instructions (contentHandler.instructions), so it
    doesn't belong inside download_assignment().
  - Keeping it separate means you can run a fast "just grab the quizzes"
    pass without re-walking/re-downloading everything else.

What gets saved, per quiz:
  {section}/{quiz title}.html              ← question review page
  {section}/{quiz title}_attachments/      ← files attached to questions
                                              (only created if there's
                                              something to put in it)

Quizzes are saved as flat pages rather than nested in their own
{quiz title}/instructions.html folder the way assignments are — a quiz
doesn't need its own dedicated folder the way an assignment does (no
submission history, etc.), so backup.py's _generate_section_index() has a
small dedicated branch for this flat shape (bare .html entries in a
section's _order.txt, with an optional "{name}_attachments" sibling for
the attachment-count badge). inject_nav_links() needed no changes — it
already walks _order.txt generically and accepts bare .html filenames
alongside directories.

Answers: a choice is only ever marked correct when the Blackboard API
returns an explicit correct-flag on it (i.e. the instructor released
answers) — this script never infers or guesses correctness. Per your
request, a student's own submitted answers are NOT saved; only the
attempt's score/status is shown, for context.

Reuses backup.py's login (config.json / userlist.json), logging, and HTML
chrome/index code directly — run it the same way you'd run backup.py.
"""

import os
import re
import sys
import html as html_lib
import time as time_module
from typing import Optional

from colorama import Fore, Style, init
init()

# Raw-response debug dumps (_debug_submissionResults.json,
# _debug_assessment_answers_grades.json) were added to diagnose two
# specific API-shape mysteries (submissionResults returning an empty body,
# then the matching-question field names) — both are resolved now. Leaving
# them on by default meant every single quiz got its own "{title}_
# attachments/" folder just to hold a debug file, even with zero real
# attachments. Off by default; set QUIZ_DEBUG_DUMPS=1 to turn them back on
# if a future API-shape mystery needs diagnosing again.
_DEBUG_DUMPS = os.environ.get('QUIZ_DEBUG_DUMPS', '').strip().lower() in ('1', 'true', 'yes')

# ── Reuse backup.py's client, chrome, index, and nav-injection code ────────
# (backup.py's own work only runs under `if __name__ == "__main__":`, so
# importing it here is safe — nothing gets auto-executed.)
import backup as bb
from backup import (
    BlackBoardClient, BB,
    log, _setup_log_file, _get_bb_class_label,
    download_file,
    inline_viewer_tags, _BB_CHROME_CSS, _bb_topbar_html,
    _generate_root_index,
    inject_nav_links,
    process_body,
)

# BB Ultra: tests/quizzes AND graded assignments share this content type —
# we disambiguate by actually querying the questions endpoint at download
# time (see download_quiz()). Classic-BB types are included for completeness
# in case any legacy course content shows up.
_QUIZ_CANDIDATE_TYPES = {
    "resource/x-bb-asmt-test-link",
    "resource/x-bb-qti-test",
    "resource/x-bb-qti-survey",
}


# Blackboard appends a GUID to a content title when another item in the
# same folder has the exact same title — its own server-side
# disambiguation, e.g. "Question de test de vérification des
# connaissances – db338bb2-5609-4374-b5b8-4a5285370524". That GUID means
# nothing to a human reading the exported file, so we strip it for
# display/filename purposes. download_quiz() only falls back to keeping
# it if stripping would cause two quizzes in the same folder to collide
# on filename.
_GUID_SUFFIX_RE = re.compile(
    r'\s*[\u2013\u2014-]\s*[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}'
    r'-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\s*$'
)


def _clean_title(title: str) -> str:
    """Strip Blackboard's auto-appended disambiguation GUID, if present."""
    return _GUID_SUFFIX_RE.sub('', title or '').strip()


# ── Small shared helper (same convention as backup.py's inline _order.txt
#    writers, factored out once instead of repeated per call-site) ─────────
def _register_order(dir_path: str, name: str) -> None:
    """Append `name` to dir_path/_order.txt if not already present."""
    try:
        os.makedirs(dir_path, exist_ok=True)
        order_path = os.path.join(dir_path, '_order.txt')
        existing = []
        if os.path.isfile(order_path):
            with open(order_path, encoding='utf-8') as f:
                existing = [l.strip() for l in f if l.strip()]
        if name not in existing:
            with open(order_path, 'a', encoding='utf-8') as f:
                f.write(name + '\n')
    except Exception:
        pass


# ── Assessment API helpers ──────────────────────────────────────────────────
def _try_get(client, path: str, indent: str = ''):
    """
    Low-level GET that always reports back what really happened (status
    code, exception text, or parsed JSON) — unlike
    BlackBoardClient.send_get_request(..., silent_on_error=True), which
    collapses every failure mode (404, 403, timeout, connection error)
    into a bare None. That made the first version of this script's log
    say "no-response" for literally every quiz, with no way to tell why.

    Returns (status_code_or_None, json_or_None, error_string_or_None).
    """
    url = f"{client.site}{path}"
    try:
        r = client.session.get(url, allow_redirects=True, timeout=15)
    except Exception as e:
        log.debug(f"{indent}      [try] {path} -> EXCEPTION: {e}")
        return None, None, str(e)

    if r.status_code == 200:
        try:
            return r.status_code, r.json(), None
        except Exception as e:
            log.debug(f"{indent}      [try] {path} -> HTTP 200 but non-JSON "
                     f"body ({e}); first 120 chars: {r.text[:120]!r}")
            return r.status_code, None, f"non-JSON body: {e}"

    log.debug(f"{indent}      [try] {path} -> HTTP {r.status_code}")
    return r.status_code, None, None


# Endpoint candidates for "give me this quiz's questions", tried in order.
# IMPORTANT: Blackboard's public REST API does not officially document a
# question-review endpoint for students, so these are educated guesses —
# only the first one (public v1) was in the original code, and it was
# never actually confirmed against a live server (the one place it was
# used before, in backup.py, wrapped the call in try/except: pass, so a
# silent failure there would have looked identical to success). The
# private v1 variants mirror the pattern already proven to work elsewhere
# in this codebase, where BB exposes richer data under /learn/api/v1/...
# (no "public") than under /learn/api/public/v1/... — e.g. groupAttempts
# for assignment submissions. Run this and check the log: whichever
# candidate is NOT an HTTP 404/403 in the [try] lines is the one to keep;
# tell me the status codes you see and I'll trim/fix this list.
_QUESTIONS_ENDPOINT_CANDIDATES = [
    ("public v1, courses/{cid}/assessments/{qid}/questions",
     "/learn/api/public/v1/courses/{cid}/assessments/{qid}/questions"),
    ("private v1, courses/{cid}/assessments/{qid}/questions",
     "/learn/api/v1/courses/{cid}/assessments/{qid}/questions"),
    ("private v1, assessments/{qid}/questions (no course prefix)",
     "/learn/api/v1/assessments/{qid}/questions"),
]


def fetch_quiz_questions(client, course_id, content_id, indent=''):
    """
    Try each candidate endpoint in _QUESTIONS_ENDPOINT_CANDIDATES until one
    answers with a usable question list.

    Returns the raw question list (possibly empty — e.g. a locked/not-yet-
    open quiz that answers 200 with zero questions) if ANY candidate
    responded with parseable data, or None if every candidate failed
    outright (404/403/exception on all of them) — the signal that this
    content item isn't quiz-shaped at all (e.g. a plain assignment sharing
    the same content type).
    """
    for label, tmpl in _QUESTIONS_ENDPOINT_CANDIDATES:
        path = tmpl.format(cid=course_id, qid=content_id)
        status, data, err = _try_get(client, path, indent)
        if status == 200 and data is not None:
            results = data.get('results') if isinstance(data, dict) else data
            if results is None:
                results = []
            log.debug(f"{indent}      [quiz] questions found via: {label} "
                     f"({len(results)} question(s))")
            return results
    log.debug(f"{indent}      [quiz] no candidate endpoint answered — "
             f"treating as non-quiz")
    return None


def fetch_deployed_assessment_type(client, course_id, content_id, indent=''):
    """
    BB Ultra gives quizzes/tests AND graded assignments the same content
    type (resource/x-bb-asmt-test-link), so content type alone can't tell
    them apart. This endpoint can: the private content-detail API nests
    the real object under contentDetail["resource/x-bb-asmt-test-link"],
    keyed by either "test" or "assignment" depending on what was actually
    deployed, and the inner object carries deployedAssessmentType ("test"
    vs "assignment") directly — confirmed via a captured HAR (Quiz 2G/3G:
    deployedAssessmentType "test", type "Test", hasAnswerableQuestions
    true, questionCount 20).

    Returns 'test', 'assignment', or None if undetermined (endpoint
    error, unexpected shape, or neither key present) — callers should
    treat None as "proceed as quiz" rather than skip, to avoid a false
    negative silently dropping a real quiz.
    """
    try:
        r = client.send_get_request(
            f"/learn/api/v1/courses/{course_id}/contents/{content_id}?expand=gradebookCategory",
            silent_on_error=True)
        if not r or r.status_code != 200:
            return None
        detail = (r.json().get('contentDetail') or {}).get('resource/x-bb-asmt-test-link') or {}
    except Exception as e:
        log.debug(f"{indent}      [quiz] assessment-type detail error: {e}")
        return None

    if 'test' in detail:
        return detail['test'].get('deployedAssessmentType') or 'test'
    if 'assignment' in detail:
        return detail['assignment'].get('deployedAssessmentType') or 'assignment'
    return None


def fetch_quiz_metadata(client, course_id, content_id, indent=''):
    """Best-effort GET /assessments/{id} — attempts allowed, time limit, etc."""
    try:
        r = client.send_get_request(
            f"/learn/api/public/v1/courses/{course_id}/assessments/{content_id}",
            silent_on_error=True)
        if r and r.status_code == 200:
            return r.json() or {}
    except Exception as e:
        log.debug(f"{indent}      [quiz] metadata endpoint error: {e}")
    return {}


def fetch_quiz_attempt_summary(client, course_id, content_id, col_id_hint='', indent=''):
    """
    Best-effort: resolve the gradebook column for this quiz and return only
    the latest attempt's score/status/date (mirrors download_assignment()'s
    column-discovery, minus everything answer/submission related — those
    aren't needed for a quiz review page).
    """
    col_id = col_id_hint or ''
    if not col_id:
        try:
            col_resp = client.send_get_request(
                f"/learn/api/public/v1/courses/{course_id}/gradebook/columns",
                silent_on_error=True)
            if col_resp and col_resp.status_code == 200:
                for col in (col_resp.json().get('results') or []):
                    if col.get('contentId') == content_id:
                        col_id = col.get('id', '')
                        break
        except Exception as e:
            log.debug(f"{indent}      [quiz] column discovery error: {e}")
    if not col_id:
        return None

    # Max points for this quiz's gradebook column — confirmed via HAR as
    # the "possible" field on the column object itself (seen e.g. nested
    # under contents/{id}'s gradingColumn, and directly on the column
    # resource) — needed to show "7/8" instead of a bare "7".
    possible = None
    try:
        col_r = client.session.get(
            f"{client.site}/learn/api/public/v1/courses/{course_id}"
            f"/gradebook/columns/{col_id}",
            allow_redirects=True, timeout=15)
        if col_r.status_code == 200:
            possible = col_r.json().get('possible')
    except Exception as e:
        log.debug(f"{indent}      [quiz] column detail fetch error: {e}")

    try:
        pub_r = client.session.get(
            f"{client.site}/learn/api/public/v1/courses/{course_id}"
            f"/gradebook/columns/{col_id}/attempts",
            params={'limit': 50}, allow_redirects=True, timeout=15)
        if pub_r.status_code != 200:
            return None
        attempts = pub_r.json().get('results', [])
    except Exception as e:
        log.debug(f"{indent}      [quiz] attempts fetch error: {e}")
        return None
    if not attempts:
        return None

    best = sorted(attempts,
                 key=lambda a: a.get('attemptDate') or a.get('created') or '',
                 reverse=True)[0]
    return {
        'status':   best.get('status', 'unknown'),
        'score':    best.get('score'),
        'possible': possible,
        'date':     best.get('attemptDate') or best.get('created') or '',
        'id':       best.get('id') or '',
    }


def fetch_quiz_submission_results(client, course_id, attempt_id, quiz_path='', indent=''):
    """
    GET /learn/api/v1/courses/{cid}/gradebook/attempts/{aid}/submissionResults

    This is the actual endpoint the Ultra web client calls on the
    student-submission-view page to show a student their own graded
    attempt — confirmed from a captured HAR of that page loading, not
    guessed. Unlike /assessments/{id}/questions (403 for students; that's
    an instructor-only endpoint) this one is student-facing by design.

    Writes the raw response body to {quiz_path}/_debug_submissionResults.json
    only when QUIZ_DEBUG_DUMPS=1 is set (see _DEBUG_DUMPS) — this was
    diagnostic scaffolding for a since-resolved bug and isn't needed on
    every normal run.

    Returns the parsed JSON dict, or None if the attempt has nothing
    reviewable (empty {} body), the request failed outright, or the body
    wasn't valid JSON.
    """
    if not attempt_id:
        return None
    path = f"/learn/api/v1/courses/{course_id}/gradebook/attempts/{attempt_id}/submissionResults"
    url  = f"{client.site}{path}"
    try:
        r = client.session.get(url, allow_redirects=True, timeout=15)
    except Exception as e:
        log.debug(f"{indent}      [try] {path} -> EXCEPTION: {e}")
        return None

    raw_text = r.text or ''
    if quiz_path and _DEBUG_DUMPS:
        try:
            os.makedirs(quiz_path, exist_ok=True)
            dump_path = os.path.join(quiz_path, '_debug_submissionResults.json')
            with open(dump_path, 'w', encoding='utf-8') as f:
                f.write(f"# HTTP {r.status_code}\n# {url}\n\n{raw_text}")
        except Exception as e:
            log.debug(f"{indent}      [quiz] couldn't write debug dump: {e}")

    if r.status_code != 200:
        log.debug(f"{indent}      [try] {path} -> HTTP {r.status_code}")
        return None

    try:
        data = r.json()
    except Exception as e:
        log.debug(f"{indent}      [quiz] submissionResults HTTP 200 but non-JSON "
                 f"body ({e}); first 200 chars: {raw_text[:200]!r}")
        return None

    if data:
        log.debug(f"{indent}      [quiz] submissionResults keys: {list(data.keys())}")
        return data

    log.debug(f"{indent}      [quiz] submissionResults returned empty body "
             f"(nothing released/reviewable for this attempt)")
    return None


def _looks_like_assignment_submission(questions: list) -> bool:
    """
    Backup heuristic for when fetch_deployed_assessment_type() comes back
    None (API hiccup / unexpected shape) — the primary signal is unusable
    and we'd otherwise default to "proceed as quiz".

    Blackboard's file/rich-text ASSIGNMENT submission tool hands a
    question's given answer back as a dict carrying rawText/displayText/
    webLocation/fileLocation keys (webLocation is literally a link to the
    assignment's own gradebook submission page) — a real Test/Quiz essay
    answer is just a plain string or a simple {rawText, displayText}
    rich-text field with no webLocation/fileLocation. Seen live on
    "Activité 5" (a graded assignment, not a quiz) — every question's
    given answer had that exact dict shape.

    Deliberately does NOT use "no released/auto-graded correct answers"
    as a signal — quizzes aren't necessarily auto-gradable (a Test can
    have manually-graded essay questions too), so that would misfire on
    legitimate quizzes.

    Returns True only when every question has the assignment-tool answer
    shape AND none of them are real choice/matching questions (a genuine
    auto-graded question type appearing anywhere rules this out
    immediately, regardless of the other questions' shape).
    """
    if not questions:
        return False
    saw_assignment_shaped = False
    for item in questions:
        qa = item.get('questionAttempt') if isinstance(item, dict) else None
        if not isinstance(qa, dict):
            qa = item if isinstance(item, dict) else {}
        q = qa.get('question') or {}
        if q.get('answers') or q.get('prompts'):
            return False  # real choice/matching question -> not an assignment
        given = qa.get('givenAnswer')
        if isinstance(given, dict) and ({'webLocation', 'fileLocation'} & given.keys()):
            saw_assignment_shaped = True
        else:
            return False
    return saw_assignment_shaped


def _questions_from_submission_results(data: dict) -> list:
    """
    Best-effort extraction of a question list from a submissionResults
    payload. Field names here are unconfirmed (we've only seen an empty
    body in the wild so far) so this is deliberately defensive/tolerant
    of several plausible shapes rather than assuming one.
    """
    if not isinstance(data, dict):
        return []
    for key in ('questions', 'results', 'answers', 'submissionResults', 'items'):
        val = data.get(key)
        if isinstance(val, list) and val:
            return val
    return []


def fetch_attempt_detail_questions(client, course_id, attempt_id, quiz_path='', indent=''):
    """
    GET /learn/api/v1/courses/{cid}/gradebook/attempts/{aid}
        ?expand=toolAttemptDetail,alignedGoals

    The actual working source of question/answer content for a student's
    own attempt — confirmed via a captured HAR returning 200 (not the 403
    assessment/answers/grades gets) with a 70KB+ body containing every
    question's text, answer choices, and the student's given answer, at
    toolAttemptDetail["resource/x-bb-assessment"]["questionAttempts"].
    Tried FIRST now; assessment/answers/grades (fetch_question_review,
    below) is instructor-only in practice (always 403 for a student) but
    kept as a fallback in case that differs for some role/course.

    Each item in questionAttempts is NOT wrapped in an outer
    "questionAttempt" key the way assessment/answers/grades results are —
    it IS the questionAttempt dict directly. Re-wrapped here as
    {"questionAttempt": item} so the shape matches what
    _render_question_html() / _questions_from_submission_results() both
    already expect, so no changes needed downstream.

    Same per-question visibility flags apply here too
    (isCorrectAnswersVisible / isScoreVisible / isResultVisible) — and
    confirmed these can be True for individual questions even when the
    assessment-level deploymentSettings say everything is hidden (Quiz
    2G/3G: deploymentSettings.isCorrectAnswerShown=False overall, but
    question #1's isCorrectAnswersVisible was True) — so a locked-down-
    looking quiz can still have some/all questions actually readable via
    this endpoint. Nothing here bypasses Blackboard's own access control:
    this only ever returns what Blackboard's API itself hands back for
    the logged-in user's own attempt.

    Writes the raw response body to {quiz_path}/_debug_attempt_detail.json
    only when QUIZ_DEBUG_DUMPS=1 is set (see _DEBUG_DUMPS).

    Returns a list of {"questionAttempt": <item>} dicts (possibly []), or
    [] on any failure.
    """
    if not attempt_id:
        return []
    path = f"/learn/api/v1/courses/{course_id}/gradebook/attempts/{attempt_id}"
    params = "?expand=toolAttemptDetail,alignedGoals"
    url = f"{client.site}{path}{params}"
    try:
        r = client.session.get(url, allow_redirects=True, timeout=15)
    except Exception as e:
        log.debug(f"{indent}      [try] {path} -> EXCEPTION: {e}")
        return []

    raw_text = r.text or ''
    if quiz_path and _DEBUG_DUMPS:
        try:
            os.makedirs(quiz_path, exist_ok=True)
            dump_path = os.path.join(quiz_path, '_debug_attempt_detail.json')
            with open(dump_path, 'w', encoding='utf-8') as f:
                f.write(f"# HTTP {r.status_code}\n# {url}\n\n{raw_text}")
        except Exception as e:
            log.debug(f"{indent}      [quiz] couldn't write debug dump: {e}")

    if r.status_code != 200:
        log.debug(f"{indent}      [try] {path} -> HTTP {r.status_code}")
        return []

    try:
        data = r.json()
    except Exception as e:
        log.debug(f"{indent}      [quiz] attempt-detail HTTP 200 but non-JSON "
                 f"body ({e}); first 200 chars: {raw_text[:200]!r}")
        return []

    tad = (data.get('toolAttemptDetail') or {}).get('resource/x-bb-assessment') or {}
    raw_items = tad.get('questionAttempts')
    if not isinstance(raw_items, list):
        return []
    log.debug(f"{indent}      [quiz] {len(raw_items)} question(s) via gradebook/attempts?expand=toolAttemptDetail")
    return [{'questionAttempt': it} for it in raw_items if isinstance(it, dict)]


def fetch_question_review(client, course_id, attempt_id, quiz_path='', indent=''):
    """
    GET /learn/api/v1/courses/{cid}/gradebook/attempts/{aid}/assessment/answers/grades
        ?expand=questionAttempt.question,questionAttempt.question.usageCount,
                questionAttempt.question.sourceInfo,questionAttempt.answerCorrectness

    This is the endpoint that actually carries content — confirmed from a
    HAR of the student-submission-view page after it finished rendering
    (submissionResults, tried first, only ever returns an empty body).
    Each item carries its own explicit visibility flags set by Blackboard
    itself:
        isCorrectAnswersVisible / isScoreVisible / isResultVisible
    These are Blackboard's own access-control signal for whether the
    instructor has released the answer key for THIS question yet — not
    every question in a quiz has to be released at once. This script
    treats that flag as authoritative: it will show a question's text
    and the student's own given answer whenever the API returns them,
    but only ever marks/labels a choice as correct when
    isCorrectAnswersVisible is explicitly true for that question.

    Writes the raw response body to
    {quiz_path}/_debug_assessment_answers_grades.json only when
    QUIZ_DEBUG_DUMPS=1 is set (see _DEBUG_DUMPS) — this was diagnostic
    scaffolding for a since-resolved bug and isn't needed on every normal
    run.

    Returns the list under data['results'] (possibly []), or [] on any
    failure.
    """
    if not attempt_id:
        return []
    path = (f"/learn/api/v1/courses/{course_id}/gradebook/attempts/"
            f"{attempt_id}/assessment/answers/grades")
    params = ("?expand=questionAttempt.question,"
              "questionAttempt.question.usageCount,"
              "questionAttempt.question.sourceInfo,"
              "questionAttempt.answerCorrectness")
    url = f"{client.site}{path}{params}"
    try:
        r = client.session.get(url, allow_redirects=True, timeout=15)
    except Exception as e:
        log.debug(f"{indent}      [try] {path} -> EXCEPTION: {e}")
        return []

    raw_text = r.text or ''
    if quiz_path and _DEBUG_DUMPS:
        try:
            os.makedirs(quiz_path, exist_ok=True)
            dump_path = os.path.join(quiz_path, '_debug_assessment_answers_grades.json')
            with open(dump_path, 'w', encoding='utf-8') as f:
                f.write(f"# HTTP {r.status_code}\n# {url}\n\n{raw_text}")
        except Exception as e:
            log.debug(f"{indent}      [quiz] couldn't write debug dump: {e}")

    if r.status_code != 200:
        log.debug(f"{indent}      [try] {path} -> HTTP {r.status_code}")
        return []

    try:
        data = r.json()
    except Exception as e:
        log.debug(f"{indent}      [quiz] answers/grades HTTP 200 but non-JSON "
                 f"body ({e}); first 200 chars: {raw_text[:200]!r}")
        return []

    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list):
        return []
    log.debug(f"{indent}      [quiz] {len(results)} question(s) via assessment/answers/grades")
    return results


# ── Rendering ────────────────────────────────────────────────────────────────
_QUIZ_CSS = """
.quiz-score-badge{display:inline-block;margin-left:14px;padding:3px 12px;
    border-radius:999px;background:#eafbea;color:#1e7e34;font-weight:700;
    font-size:.85rem;vertical-align:middle;}
.quiz-meta{color:#666;font-size:.85rem;margin:0 0 24px 0;}
.quiz-meta span{margin-right:18px;}
.quiz-q{border:1px solid #e2e5ea;border-radius:10px;padding:18px 22px;margin:0 0 18px 0;
    background:#fff;}
.quiz-q-head{display:flex;gap:12px;align-items:center;margin-bottom:10px;}
.quiz-q-num{color:#6b46c1;font-weight:700;font-size:.85rem;width:26px;height:26px;
    border:2px solid #6b46c1;border-radius:50%;display:flex;align-items:center;
    justify-content:center;flex:0 0 26px;box-sizing:border-box;line-height:1;padding:0;
    text-align:center;}
.quiz-q-type{font-size:.72rem;color:#888;text-transform:uppercase;letter-spacing:.05em;}
.quiz-q-pts{margin-left:auto;font-size:.78rem;color:#888;}
.quiz-q-text{font-size:.95rem;line-height:1.5;margin:0 0 14px 38px;}
.quiz-q-choices{list-style:none;padding:0;margin:0 0 0 38px;}
.quiz-q-choices li{display:flex;align-items:flex-start;gap:10px;padding:10px 14px;
    border:1px solid #e2e5ea;border-radius:6px;margin-bottom:8px;font-size:.88rem;
    line-height:1.4;background:#fafbfc;transition:background .12s,border-color .12s;}
.quiz-q-choices li:hover{background:#f2f0fb;border-color:#d9d3f2;}
.quiz-choice-radio{width:13px;height:13px;border-radius:50%;border:2px solid #c7cbd1;
    flex:0 0 13px;margin-top:2px;position:relative;background:#fff;box-sizing:border-box;}
.quiz-q-given .quiz-choice-radio{border-color:#6b46c1;background:#6b46c1;}
.quiz-choice-letter{font-weight:700;color:#555;flex:0 0 auto;}
.quiz-choice-text{flex:1;}
.quiz-choice-tag{display:block;font-style:italic;color:#6b46c1;font-size:.78rem;margin-top:2px;}
.quiz-q-correct{background:#eafbea;border-color:#bfe8bf;}
.quiz-q-correct .quiz-choice-radio{border-color:#1e7e34;background:#1e7e34;}
.quiz-q-given.quiz-q-wrong-given{background:#fdeceb;border-color:#f3c6c2;}
.quiz-q-given.quiz-q-wrong-given .quiz-choice-radio{border-color:#c0392b;background:#c0392b;}
.quiz-plain-answer{margin:0 0 0 38px;font-size:.9rem;color:#333;}
.quiz-q-matching{width:calc(100% - 38px);margin:8px 0 0 38px;display:flex;flex-direction:column;gap:8px;}
.quiz-q-match-row{display:grid;grid-template-columns:auto 22px 1fr;align-items:center;gap:0;}
.quiz-q-match-prompt{display:flex;align-items:center;gap:10px;font-size:.88rem;color:#333;
    padding-right:14px;min-width:110px;}
.quiz-q-match-arrow{color:#c7c2e0;font-size:.9rem;text-align:center;}
.quiz-q-match-answer{flex:1;background:#f2f0fb;border:1px solid #e4e0f6;border-radius:8px;
    padding:9px 14px;font-size:.88rem;color:#333;}
.quiz-q-match-answer.quiz-q-match-unanswered{background:#fafafa;border-color:#eee;color:#999;
    font-style:italic;}
.quiz-q-num-sm{display:inline-flex;align-items:center;justify-content:center;width:20px;
    height:20px;border:2px solid #6b46c1;border-radius:50%;color:#6b46c1;font-weight:700;
    font-size:.72rem;box-sizing:border-box;line-height:1;flex:0 0 20px;}
.quiz-footnote{margin-top:36px;padding-top:12px;border-top:1px solid #eee;
    font-size:.72rem;color:#c2c2c2;}
.quiz-empty{color:#999;margin-left:38px;}
"""


def _rich_text(field) -> str:
    """BB 'rich text' fields come as {rawText, displayText, ...}; prefer
    displayText (already HTML) and fall back to escaped rawText.
    Raw extraction only — no image localization. Use _localize_rich_text()
    for anything that ends up in the saved page (question text, choice
    text, free-text given answers)."""
    if isinstance(field, dict):
        disp = field.get('displayText')
        if disp:
            return disp
        raw = field.get('rawText') or ''
        return html_lib.escape(raw)
    if field is None:
        return ''
    return html_lib.escape(str(field))


def _localize_rich_text(field, client, attach_dir: str, indent: str = '') -> str:
    """
    Same extraction as _rich_text(), then piped through backup.py's
    process_body() — the same image-download/link-rewrite/attachment
    handling every other content page in this codebase already gets.
    Question text and answer choices can embed the exact same things a
    content body can (inline images, linked files, iframes) — without
    this they'd point at an authenticated Blackboard URL that's dead in
    an offline export.

    Falls back to the raw (unprocessed) text on any failure — a
    slightly-broken-but-visible question beats a page that doesn't
    save at all.
    """
    raw_html = _rich_text(field)
    if not raw_html:
        return raw_html
    try:
        return process_body(raw_html, client.session, client.site,
                            indent=indent,
                            attachments_subdir=os.path.basename(attach_dir))
    except Exception as e:
        log.debug(f"{indent}      [quiz] process_body failed on question content, "
                 f"using raw text instead: {e}")
        return raw_html


def _matching_prompt_text(p, client=None, attach_dir: str = '', indent: str = '') -> str:
    """
    Extract display text for one 'matching' question prompt item.

    q['answers'] items carry their text under answerText, so by symmetry
    we first try a small set of plausible key names for q['prompts'] items
    (text / promptText / prompt / answerText / content), each of which
    might itself be a plain string or a rich-text {rawText, displayText}
    dict. If p is itself directly rich-text-shaped, that's tried too.

    When client/attach_dir are given, the resolved text is run through
    _localize_rich_text() so an image embedded in a matching prompt gets
    downloaded/rewritten like everywhere else.

    None of this has been confirmed against a live payload yet (we only
    have the rendered page, not the raw JSON, for this shape) — rather
    than silently rendering blank again like last time, an unrecognized
    shape shows its raw repr inline so the real key name is visible
    without needing to dig through a debug dump file.
    """
    def _resolve(val):
        if client is not None:
            return _localize_rich_text(val, client, attach_dir, indent)
        return _rich_text(val)

    if isinstance(p, str):
        return html_lib.escape(p)
    if not isinstance(p, dict):
        return html_lib.escape(str(p))

    for key in ('text', 'promptText', 'prompt', 'answerText', 'content', 'label'):
        val = p.get(key)
        if isinstance(val, dict):
            rt = _resolve(val)
            if rt:
                return rt
        elif isinstance(val, str) and val.strip():
            return html_lib.escape(val)

    rt = _resolve(p)
    if rt:
        return rt

    log.debug(f"      [quiz] unrecognized matching-prompt shape: {p!r}")
    return (f'<span style="color:#c0392b;font-style:italic;">'
            f'[unrecognized prompt shape: {html_lib.escape(str(p))[:200]}]</span>')


_QTYPE_LABELS = {
    'multipleanswer':  'Choix multiples',
    'multiplechoice':  'Choix multiples',
    'eitherOr':        'Vrai / Faux',
    'truefalse':       'Vrai / Faux',
    'matching':        'Association',
    'fillintheblank':  'Texte à trous',
    'fillinmultiple':  'Texte à trous',
    'essay':           'Réponse développée',
    'shortanswer':     'Réponse courte',
    'ordering':        'Classement',
}


def _render_question_html(item: dict, idx: int, client=None, attach_dir: str = '', indent: str = '') -> tuple:
    """
    Render one item from assessment/answers/grades (shape:
    {"questionAttempt": {questionType, givenAnswer, question: {...},
    isCorrectAnswersVisible, isScoreVisible, isResultVisible, ...}}).

    Correctness is NEVER inferred: a choice is only ever labeled correct
    when Blackboard's own isCorrectAnswersVisible flag is true for that
    specific question AND the answer object itself carries an explicit
    correctness field. When the instructor hasn't released the answer key
    for a question yet, this renders the question and the student's own
    given answer only — no per-question banner; the caller adds a single
    quiet page-level note if any question wasn't released.

    Defensive throughout: BB question shapes vary a lot (MCQ, true/false,
    essay, fill-in-blank, matching, ...) and aren't fully documented, so
    unknown/missing fields degrade to "show what we have" instead of
    crashing the page.

    client/attach_dir, when given, route question text, choice text, and
    matching prompts through _localize_rich_text() so embedded images get
    downloaded and links rewritten instead of pointing at an
    authenticated Blackboard URL. Falls back to plain (unprocessed) text
    when client is None.

    Returns (html_string, released: bool).
    """
    def _resolve(field):
        if client is not None:
            return _localize_rich_text(field, client, attach_dir, indent)
        return _rich_text(field)

    qa = item.get('questionAttempt') if isinstance(item, dict) else None
    if not isinstance(qa, dict):
        qa = item if isinstance(item, dict) else {}
    q = qa.get('question') or {}

    qtype_raw    = qa.get('questionType') or q.get('questionType') or 'UNKNOWN'
    qtype_label  = _QTYPE_LABELS.get(qtype_raw, qtype_raw.upper())
    answer_type  = q.get('answerType') or ''
    qtext        = _resolve(q.get('questionText')) or '<em>(texte indisponible)</em>'
    points       = q.get('points') or ''
    given        = qa.get('givenAnswer')
    answers      = q.get('answers') or []
    correct_ok   = bool(qa.get('isCorrectAnswersVisible'))

    parts = [f'<div class="quiz-q" id="q{idx}">']
    parts.append(
        f'  <div class="quiz-q-head"><span class="quiz-q-num">{idx}</span>'
        f'<span class="quiz-q-type">{html_lib.escape(qtype_label)}</span>'
        + (f'<span class="quiz-q-pts">{html_lib.escape(str(points))} pt(s)</span>' if points else '')
        + '</div>')
    parts.append(f'  <div class="quiz-q-text">{qtext}</div>')

    if qtype_raw == 'matching' and (q.get('prompts') or []):
        # Matching / "mise en correspondance": q['prompts'] holds the
        # left-hand items (e.g. "1G", "2G", ...) and qa['givenAnswers']
        # (plural — NOT the singular 'givenAnswer' every other question
        # type uses) holds, positionally aligned with prompts, the index
        # into q['answers'] the student matched each prompt to (None/
        # missing entry = left blank).
        prompts     = q.get('prompts') or []
        given_idxs  = qa.get('givenAnswers')
        if not isinstance(given_idxs, list):
            given_idxs = []
        parts.append('  <div class="quiz-q-matching">')
        for i, p in enumerate(prompts):
            ptext = _matching_prompt_text(p, client, attach_dir, indent)
            gi = given_idxs[i] if i < len(given_idxs) else None
            if isinstance(gi, int) and 0 <= gi < len(answers):
                a = answers[gi]
                atext = _resolve(a.get('answerText')) if isinstance(a, dict) else html_lib.escape(str(a))
                ans_cls = 'quiz-q-match-answer'
            else:
                atext = 'Non répondu'
                ans_cls = 'quiz-q-match-answer quiz-q-match-unanswered'
            letter = chr(65 + i) if i < 26 else str(i + 1)
            parts.append(
                f'    <div class="quiz-q-match-row">'
                f'<span class="quiz-q-match-prompt"><span class="quiz-q-num-sm">{letter}</span>{ptext}</span>'
                f'<span class="quiz-q-match-arrow">&#8594;</span>'
                f'<span class="{ans_cls}">{atext}</span>'
                f'</div>')
        parts.append('  </div>')
    elif answers and isinstance(given, list) and len(given) == len(answers):
        # MCQ / multipleanswer style — given[i] tells us which choices the
        # student picked, positionally aligned with answers[i].
        parts.append('  <ul class="quiz-q-choices">')
        for i, a in enumerate(answers):
            atext = _resolve(a.get('answerText')) if isinstance(a, dict) else html_lib.escape(str(a))
            was_given = bool(given[i]) if i < len(given) else False
            is_correct = None
            if correct_ok and isinstance(a, dict):
                if 'correct' in a or 'isCorrect' in a:
                    is_correct = bool(a.get('correct') or a.get('isCorrect'))
            cls_bits = []
            if is_correct:
                cls_bits.append('quiz-q-correct')
            if was_given:
                cls_bits.append('quiz-q-given')
                if is_correct is False:
                    cls_bits.append('quiz-q-wrong-given')
            cls = f' class="{" ".join(cls_bits)}"' if cls_bits else ''
            letter = chr(65 + i) if i < 26 else str(i + 1)
            tag = ''
            if was_given:
                tag += '<span class="quiz-choice-tag">Réponse choisie</span>'
            if is_correct:
                tag += '<span class="quiz-choice-tag">&#10003; Correct</span>'
            parts.append(
                f'    <li{cls}><span class="quiz-choice-radio"></span>'
                f'<span class="quiz-choice-letter">{letter}.</span>'
                f'<span class="quiz-choice-text">{atext}{tag}</span></li>')
        parts.append('  </ul>')
    elif answer_type == 'true_false' or (isinstance(given, bool) and not answers):
        label = 'Vrai' if given else ('Faux' if given is False else 'Non répondu')
        parts.append(f'  <div class="quiz-plain-answer">Réponse donnée&nbsp;: '
                     f'<strong>{html_lib.escape(label)}</strong></div>')
    elif given not in (None, [], ''):
        # Fallback for essay / fill-in-blank / other shapes we haven't
        # specifically mapped. `given` is sometimes a rich-text dict
        # (rawText/displayText[/webLocation/fileLocation] — BB's
        # essay/file-response answer shape) rather than a plain string;
        # resolve it the same way question text is resolved instead of
        # dumping the raw Python dict repr (str(given)) onto the page.
        if isinstance(given, dict):
            free_text = _resolve(given) or '<em>(réponse non lisible)</em>'
        else:
            free_text = html_lib.escape(str(given))
        parts.append(f'  <div class="quiz-plain-answer">Réponse donnée&nbsp;: '
                     f'{free_text}</div>')
    else:
        parts.append('  <div class="quiz-plain-answer"><em>Aucune réponse enregistrée.</em></div>')

    parts.append('</div>')
    return '\n'.join(parts), correct_ok


# ── Per-quiz downloader ──────────────────────────────────────────────────────
def download_quiz(content, save_path: str, client, indent: str = '') -> bool:
    """
    Download one quiz/test content item as a single flat page:
      {save_path}/{quiz title}.html
      {save_path}/{quiz title}_attachments/    (only created if there's
                                                 something to put in it —
                                                 question file attachments,
                                                 or debug dumps)

    No longer nests each quiz in its own {quiz title}/ subfolder — that
    matched backup.py's assignment convention (name/instructions.html) but
    quizzes don't need a dedicated folder the way assignments do (no
    per-assignment submission history etc.), so a flat page + a sibling
    "_attachments" folder is simpler to browse. _generate_section_index()
    in backup.py has a dedicated branch for this exact flat-file shape
    (bare .html entries in a section's _order.txt, with an optional
    "{name}_attachments" sibling for the attachment-count badge) — see
    the corresponding edit there. inject_nav_links()/_collect_ordered_pages()
    needed no changes: they already walk _order.txt entries generically and
    accept bare .html filenames alongside directories.

    Called only for content types the caller has already classified as
    quiz-candidates (see _QUIZ_CANDIDATE_TYPES in the tree walker).
    Question/answer review content is added, best-effort, only when a
    completed attempt exists — no instructions/description text is
    fetched or saved (quiz-only, not a content-page mirror). Only
    returns False on an actual write failure or a detected non-quiz.
    """
    course_id, content_id = content.course.id, content.id
    display_title = _clean_title(content.title) or (content.title or 'quiz')
    title_safe = re.sub(r'[<>:"/\\|?*]', '-', display_title).strip().rstrip('. ')
    page_path  = os.path.join(save_path, title_safe + '.html')

    # Collision guard: if stripping the GUID makes this quiz's filename
    # collide with a different quiz already saved in this same folder,
    # fall back to the original (GUID-suffixed) title rather than
    # silently overwriting the earlier one.
    if os.path.exists(page_path):
        fallback_title = content.title or 'quiz'
        fallback_safe  = re.sub(r'[<>:"/\\|?*]', '-', fallback_title).strip().rstrip('. ')
        fallback_path  = os.path.join(save_path, fallback_safe + '.html')
        if fallback_safe != title_safe and not os.path.exists(fallback_path):
            display_title = fallback_title
            title_safe    = fallback_safe
            page_path     = fallback_path

    attach_dir = os.path.join(save_path, title_safe + '_attachments')

    # Classification at the tree-walker level only filters by content type
    # (resource/x-bb-asmt-test-link), which BB Ultra reuses for BOTH real
    # tests/quizzes AND graded assignments — so a genuine assignment can
    # reach here too. deployedAssessmentType (see
    # fetch_deployed_assessment_type()) is the actual signal that tells
    # them apart; assignments are already fully handled by backup.py's
    # download_assignment() (submissions, instructor attachments, etc.),
    # so one landing here gets skipped rather than half-processed through
    # the quiz-only path. A None result (endpoint error / unexpected
    # shape) is treated as "proceed as quiz" rather than skipped, so an
    # API hiccup can't silently drop a real quiz.
    assessment_type = fetch_deployed_assessment_type(client, course_id, content_id, indent)
    if assessment_type not in (None, 'test'):
        log.info(f"{indent}   {Fore.YELLOW}⚠ Skipped (this is a Blackboard Assignment, not a "
                 f"Test/Quiz — already handled by backup.py's download_assignment()): "
                 f"{content.title}{Style.RESET_ALL}")
        return False

    os.makedirs(save_path, exist_ok=True)
    log.info(f"{indent}   {Fore.CYAN}Quiz: {display_title}{Style.RESET_ALL}")

    meta              = fetch_quiz_metadata(client, course_id, content_id, indent)
    col_id_hint       = meta.get('gradeColumnId') or ''
    attempt           = fetch_quiz_attempt_summary(client, course_id, content_id, col_id_hint, indent)

    # Best-effort question/answer content, tried in order of what's
    # actually confirmed accessible to a student (via captured HARs):
    #   1. gradebook/attempts/{id}?expand=toolAttemptDetail — the real
    #      primary source; 200 for the student's own attempt, carries full
    #      question text/answers/given-answer even when the assessment-
    #      level deploymentSettings look fully locked down.
    #   2. assessment/answers/grades — confirmed 403 for a student in
    #      practice (instructor-only) but kept as a fallback in case that
    #      differs for some role/course.
    #   3. submissionResults — confirmed to only ever return an empty body
    #      in practice, kept as a last-resort fallback.
    # Debug dumps land in attach_dir (created on demand by the dump
    # functions themselves) so there's still exactly one companion folder
    # per quiz, not several.
    questions = []
    if attempt and attempt.get('id'):
        questions = fetch_attempt_detail_questions(client, course_id, attempt['id'], attach_dir, indent)
        if not questions:
            questions = fetch_question_review(client, course_id, attempt['id'], attach_dir, indent)
        if not questions:
            sub_results = fetch_quiz_submission_results(client, course_id, attempt['id'], attach_dir, indent)
            if sub_results:
                questions = _questions_from_submission_results(sub_results)

    # Second-line check, only reached when deployedAssessmentType came back
    # undetermined (None) above: if the fetched answers themselves have
    # the shape Blackboard's assignment-submission tool produces, bail
    # out now — before downloading any attachments or writing a page —
    # rather than saving an assignment as if it were a quiz. See
    # _looks_like_assignment_submission() for why this doesn't rely on
    # "no auto-graded answers" as a signal.
    if assessment_type is None and _looks_like_assignment_submission(questions):
        log.info(f"{indent}   {Fore.YELLOW}⚠ Skipped (answer shape matches Blackboard's "
                 f"assignment-submission tool, not a Test/Quiz — deployedAssessmentType "
                 f"was undetermined for this item): {content.title}{Style.RESET_ALL}")
        return False

    if questions:
        n_released = sum(1 for it in questions
                         if (it.get('questionAttempt') or it).get('isCorrectAnswersVisible'))
        log.info(f"{indent}      ({len(questions)} question(s) found, "
                 f"{n_released} with correction released)")
    elif attempt:
        log.info(f"{indent}   {Fore.YELLOW}⚠ Attempt found but nothing reviewable via the API yet "
                 f"(feedback likely not released): {content.title}{Style.RESET_ALL}")
    else:
        log.info(f"{indent}   {Fore.YELLOW}⚠ No attempt yet — saving description/consignes only: "
                 f"{content.title}{Style.RESET_ALL}")

    # ── Files attached directly to individual questions (diagrams, etc.) ────
    n_attach = 0
    for item in questions:
        qa_ = item.get('questionAttempt') if isinstance(item, dict) else None
        q_  = (qa_ or {}).get('question') or (item if isinstance(item, dict) else {})
        for fa in (q_.get('fileAttachments') or []):
            fa_url  = fa.get('downloadUrl') or fa.get('url') or ''
            fa_name = fa.get('fileName') or fa.get('name') or 'attachment'
            if fa_url:
                if download_file(client, fa_url, fa_name, attach_dir):
                    n_attach += 1

    # ── Metadata strip (attempts allowed / time limit / last attempt) ───────
    def _fmt_num(x):
        if x is None:
            return None
        try:
            f = float(x)
            return str(int(f)) if f == int(f) else str(f)
        except (TypeError, ValueError):
            return str(x)

    meta_bits = []
    if meta.get('attemptsAllowed'):
        meta_bits.append(f"Tentatives autorisées&nbsp;: {html_lib.escape(str(meta['attemptsAllowed']))}")
    if meta.get('timeLimit'):
        meta_bits.append(f"Temps limite&nbsp;: {html_lib.escape(str(meta['timeLimit']))} min")

    score_badge_html = ''
    if attempt:
        score_num    = _fmt_num(attempt.get('score'))
        possible_num = _fmt_num(attempt.get('possible'))
        if score_num is not None and possible_num is not None:
            score_txt = f"{score_num}/{possible_num}"
        elif score_num is not None:
            score_txt = score_num
        else:
            score_txt = '—'
        meta_bits.append(f"Dernière tentative&nbsp;: {html_lib.escape(str(attempt['status']))} "
                         f"(score&nbsp;: {html_lib.escape(score_txt)})")
        if score_num is not None:
            score_badge_html = (f'<span class="quiz-score-badge">'
                               f'{html_lib.escape(score_txt)}</span>')
    meta_html = (f'<div class="quiz-meta">{"  ".join(f"<span>{b}</span>" for b in meta_bits)}</div>'
                if meta_bits else '')

    if questions:
        # Rendered defensively per-question: BB question shapes vary a lot
        # and aren't fully documented, so one malformed/unexpected-shaped
        # question shouldn't take the rest of the quiz page down with it.
        rendered = []
        for i, q_item in enumerate(questions):
            try:
                rendered.append(_render_question_html(q_item, i + 1, client, attach_dir, indent))
            except Exception as e:
                log.debug(f"{indent}      [quiz] question {i + 1} render error: {e}")
                rendered.append((
                    f'<div class="quiz-q" id="q{i + 1}">'
                    f'<div class="quiz-q-head"><span class="quiz-q-num">{i + 1}</span></div>'
                    f'<div class="quiz-plain-answer"><em>Erreur d\'affichage pour cette question '
                    f'(contenu inattendu de l\'API).</em></div></div>',
                    True))
        questions_html = '\n'.join(html for html, _released in rendered)
        if not all(released for _html, released in rendered):
            questions_html += ('\n<div class="quiz-footnote">Correction non publiée par '
                              'l\'enseignant pour une ou plusieurs questions.</div>')
    elif attempt:
        questions_html = ('<p class="quiz-empty">Tentative trouvée, mais la correction / le détail '
                          'des questions n\'est pas encore accessible via l\'API '
                          '(non publié par l\'enseignant).</p>')
    else:
        # Covers both "no attempt started yet" (including timed quizzes
        # not yet begun) and "attempted but nothing at all came back from
        # any endpoint" — no instructions/description exist in this
        # quiz-only page to fall back on, so this is always the floor.
        questions_html = '<p class="quiz-empty">Aucune tentative commencée pour le moment.</p>'

    # page_dir is save_path now (the page is flat, not in its own folder) —
    # inline_viewer_tags() only uses this to locate the vendored pdf.js
    # assets by walking upward, so it works the same regardless of nesting.
    viewer_tags   = inline_viewer_tags(save_path)
    chapter_name  = html_lib.escape(os.path.basename(save_path) or '')
    page = f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html_lib.escape(display_title)}</title>
{viewer_tags}<style>
*,*::before,*::after{{box-sizing:border-box;}}
body{{font-family:Arial,sans-serif;font-size:14px;line-height:1.6;
     color:#222;background:#fff;margin:0;padding:0;}}
{_BB_CHROME_CSS}
{_QUIZ_CSS}
.bb-content{{max-width:820px;padding:0 40px 80px 40px;}}
img{{max-width:100%;height:auto;display:block;margin:12px 0;}}
</style></head>
<body>{_bb_topbar_html(chapter_name)}
<div class="bb-page-header"><h1>{html_lib.escape(display_title)}</h1>{score_badge_html}</div>
<div class="bb-content">
{meta_html}
{questions_html}
</div>
</body></html>"""

    try:
        with open(page_path, 'w', encoding='utf-8') as f:
            f.write(page)
        log.info(f"{indent}      {Fore.GREEN}✓ Saved: {title_safe}.html "
                 f"({n_attach} attachment(s)){Style.RESET_ALL}")
    except Exception as e:
        log.error(f"{indent}      {Fore.RED}✗ {title_safe}.html: {e}{Style.RESET_ALL}")
        return False

    # Register into the parent section's manifest as a bare .html filename
    # (not a folder name) — this is what makes the flat page visible to
    # _generate_section_index() and _collect_ordered_pages()/
    # inject_nav_links() in backup.py.
    _register_order(save_path, title_safe + '.html')
    return True


# ── Course-tree walker (quiz-only) ──────────────────────────────────────────
def download_course_quizzes(course, save_location: str = './quiz_downloads') -> dict:
    log.info(f"\n{Fore.CYAN}{'=' * 70}{Style.RESET_ALL}")
    log.info(f"{Fore.CYAN}Scanning for quizzes: {course.name}{Style.RESET_ALL}")
    log.info(f"{Fore.CYAN}{'=' * 70}{Style.RESET_ALL}\n")

    stats = dict(quizzes=0, skipped_assignment=0, errors=0)

    def walk(content, path, level=0) -> int:
        """Returns how many quizzes were found in this content's subtree."""
        indent       = "  " * level
        content_type = content.content_handler.id if content.content_handler else "unknown"
        is_candidate = (not content.has_children) and content_type in _QUIZ_CANDIDATE_TYPES

        if is_candidate:
            log.debug(f"{indent}[?] {content.title}  [type={content_type}]")
            try:
                if download_quiz(content, path, content.client, indent=indent):
                    stats['quizzes'] += 1
                    return 1
                stats['skipped_assignment'] += 1
            except Exception as e:
                log.error(f"{indent}   {Fore.RED}✗ Quiz error ({content.title}): {e}{Style.RESET_ALL}")
                stats['errors'] += 1
            return 0

        if content.has_children:
            log.debug(f"{indent}[D] {content.title}")
            try:
                children = list(content.children())
            except Exception as e:
                log.error(f"{indent}   {Fore.RED}✗ Children error: {e}{Style.RESET_ALL}")
                stats['errors'] += 1
                return 0

            # Flatten "wrapper" sections that only contain a single item
            # (e.g. a subsection created purely to hold one quiz). Giving
            # that its own folder is just an extra click for no
            # organizational benefit, so pass that one child straight
            # through at the SAME path/level instead of nesting it in a
            # folder named after this section.
            if len(children) == 1:
                return walk(children[0], path, level)

            child_path = os.path.join(path, content.title_safe)
            found = 0
            for child in children:
                found += walk(child, child_path, level + 1)
            # Only wire this folder into its parent's manifest if it
            # actually contains a quiz somewhere below — sections with no
            # quizzes at all shouldn't appear as empty folders.
            if found:
                log.info(f"{indent}[D] {content.title}  ({found} quiz(zes) inside)")
                _register_order(path, content.title_safe)
            return found

        return 0  # leaf, not a quiz candidate (regular page/file/etc.)

    base_path = os.path.join(save_location, course.name_safe)

    try:
        contents = course.contents()
    except Exception as e:
        log.error(f"{Fore.RED}✗ Could not get contents: {e}{Style.RESET_ALL}")
        return stats

    total_found = 0
    for content in contents:
        total_found += walk(content, base_path, level=0)

    if total_found:
        _register_order(save_location, course.name_safe)

    log.info(f"\n{'-' * 70}")
    log.info(f"Done: {course.name}")
    log.info(f"  {Fore.GREEN}✓ Quizzes saved      : {stats['quizzes']}{Style.RESET_ALL}")
    log.info(f"  {Fore.YELLOW}⚠ Skipped (assignment)   : {stats['skipped_assignment']}{Style.RESET_ALL}")
    log.info(f"  {Fore.RED}✗ Errors             : {stats['errors']}{Style.RESET_ALL}")
    log.info(f"{'-' * 70}\n")

    # ── Build navigable indexes + inject Précédent/Suivant, reusing backup.py ──
    if stats['quizzes'] > 0:
        log.info(f"{Fore.CYAN}Injecting navigation links...{Style.RESET_ALL}")
        class_idx  = os.path.join(os.path.abspath(save_location), 'index.html')
        nav_count  = inject_nav_links(base_path, root_index_path=class_idx)
        log.info(f"  {Fore.GREEN}✓ Navigation added to {nav_count} HTML file(s){Style.RESET_ALL}")
        batch_root_idx = os.path.join(os.path.dirname(os.path.abspath(save_location)), 'index.html')
        _generate_root_index(save_location, parent_index_path=batch_root_idx)

    return stats


# ── Per-user run (mirrors backup.py's run_for_user, trimmed to quizzes) ────
def run_quizzes_for_user(username: str, password: str, config: dict,
                         class_label: str = '', start_time: float = 0.0) -> bool:
    import shutil

    def _copy_recent_log():
        # Mirrors backup.py's own recent.log copy-on-exit, but writes to a
        # separate file (recent_quiz.log) so a quiz run never overwrites
        # backup.py's recent.log for the same class, or vice versa.
        try:
            if bb.log_filename:
                os.makedirs('./logs', exist_ok=True)
                shutil.copy2(bb.log_filename, './logs/recent_quiz.log')
        except Exception:
            pass

    site        = config.get('site', 'https://esprit.blackboard.com')
    # Separate output tree by default so this never collides with a full
    # backup.py run's _order.txt / index.html for the same class.
    custom_path = config.get('quiz_custom_path', '').strip() or \
                 (config.get('custom_path', '').strip() + '_quizzes'
                  if config.get('custom_path', '').strip() else '')

    if start_time == 0.0:
        start_time = time_module.time()

    cookie_string  = config.get('cookie_string')
    cookies_loaded = bool(cookie_string)

    log.info(f"\n{Fore.CYAN}Site:{Style.RESET_ALL} {site}")
    log.info(f"{Fore.CYAN}User:{Style.RESET_ALL} {username}")
    log.info("Connecting...")

    try:
        client = BlackBoardClient(
            username=username, password=password, site=site,
            save_location='./downloads_tmp', thread_count=8,
            use_manifest=True, backup_files=False)

        if cookies_loaded:
            for cname, cvalue in cookie_string.items():
                client.session.cookies.set(cname, cvalue)
            me = client.session.get(f"{site}/learn/api/public/v1/users/me")
            if me.status_code != 200:
                log.error(f"{Fore.RED}✗ Cookie auth failed (HTTP {me.status_code}){Style.RESET_ALL}")
                return False
            client.user_id = me.json().get('id')
            log.info(f"{Fore.GREEN}✓ Login successful!{Style.RESET_ALL}")
        else:
            success, _ = client.login()
            if not success:
                log.error(f"{Fore.RED}✗ Login failed for {username}!{Style.RESET_ALL}")
                return False
            log.info(f"{Fore.GREEN}✓ Login successful!{Style.RESET_ALL}")

        courses = client.courses()
        log.info(f"\n{Fore.GREEN}✓ Found {len(courses)} courses:{Style.RESET_ALL}\n")
        for i, c in enumerate(courses, 1):
            log.info(f"  [{i:2d}] {c.name}")

        bb_label = class_label or _get_bb_class_label(client, courses)
        _setup_log_file(f"quiz_{bb_label}")
        log.info(f"{Fore.CYAN}Class:{Style.RESET_ALL} {bb_label}")

        if custom_path:
            save_location = os.path.abspath(os.path.join(custom_path, bb_label))
            log.info(f"[config] quiz output path (per-class) = {save_location}")
        else:
            save_location = os.path.abspath(f'output/{bb_label}_quizzes')
        os.makedirs(save_location, exist_ok=True)

        # ── course: from config or prompt ────────────────────────────────────
        cfg_course = config.get('course')
        if cfg_course and str(cfg_course).strip():
            choice = str(cfg_course).strip().lower()
            log.info(f"[config] course = {choice}")
        else:
            log.info(f"\n{Fore.YELLOW}{'=' * 70}")
            log.info("Course Selection:")
            log.info("  [a] Scan ALL courses for quizzes")
            log.info("  [#] Course number")
            log.info("  [q] Quit")
            log.info(f"{'=' * 70}{Style.RESET_ALL}")
            while True:
                choice = input("\nChoice: ").strip().lower()
                if choice == 'q':
                    log.info("Goodbye!")
                    return True
                if choice == 'a':
                    break
                try:
                    idx = int(choice) - 1
                    if 0 <= idx < len(courses):
                        break
                    log.error(f"{Fore.RED}✗ Invalid number{Style.RESET_ALL}")
                except ValueError:
                    log.error(f"{Fore.RED}✗ Invalid input{Style.RESET_ALL}")

        all_stats = {}
        if choice == 'a':
            for c in courses:
                all_stats[c.name] = download_course_quizzes(c, save_location=save_location)
        else:
            try:
                idx = int(choice) - 1
            except ValueError:
                idx = -1
            if 0 <= idx < len(courses):
                c = courses[idx]
                all_stats[c.name] = download_course_quizzes(c, save_location=save_location)
            else:
                log.error(f"{Fore.RED}✗ Invalid course choice: '{choice}'{Style.RESET_ALL}")

        if all_stats:
            gq = sum(s['quizzes']          for s in all_stats.values())
            gk = sum(s['skipped_assignment'] for s in all_stats.values())
            ge = sum(s['errors']           for s in all_stats.values())

            batch_root     = os.path.dirname(os.path.abspath(save_location))
            batch_root_idx = os.path.join(batch_root, 'index.html')
            _generate_root_index(save_location, parent_index_path=batch_root_idx)
            _generate_root_index(batch_root)

            elapsed = time_module.time() - start_time
            h, rem = divmod(int(elapsed), 3600)
            m, s   = divmod(rem, 60)
            time_str = f"{h}h {m}m {s}s" if h else f"{m}m {s}s" if m else f"{s}s"

            log.info(f"\n{'=' * 70}")
            log.info(f"SUMMARY [{bb_label}] — {len(all_stats)} course(s) scanned")
            log.info(f"  Quizzes saved      : {gq}")
            log.info(f"  Skipped (assignment)   : {gk}")
            log.info(f"  Errors             : {ge}")
            log.info(f"  Time               : {time_str}")
            log.info("=" * 70)

        log.info(f"\nDone! Quiz files -> {save_location}/")
        log.info(f"Log         -> {bb.log_filename}")
        _copy_recent_log()
        return True

    except KeyboardInterrupt:
        log.warning(f"\n{Fore.YELLOW}⚠ Interrupted{Style.RESET_ALL}")
        _copy_recent_log()
        raise
    except Exception as e:
        log.error(f"\n{Fore.RED}✗ {e}{Style.RESET_ALL}")
        import traceback; traceback.print_exc()
        _copy_recent_log()
        return False


def main():
    import json
    import getpass

    log.info("=" * 70)
    log.info("ESPRIT Quiz-Only Downloader")
    log.info("=" * 70 + "\n")

    config = {}
    for config_path in ['config.json', 'BB-ARCHIVE/config.json']:
        if os.path.exists(config_path):
            try:
                with open(config_path) as f:
                    config = json.load(f)
                log.info(f"✓ Loaded {config_path}")
                break
            except Exception as e:
                log.warning(f"⚠ {config_path} error: {e}")
    else:
        log.warning("⚠ No config.json found, will prompt for input")

    userlist_paths = ['userlist.json', 'BB-ARCHIVE/userlist.json']
    users = []
    for ul_path in userlist_paths:
        if os.path.exists(ul_path):
            try:
                with open(ul_path) as f:
                    users = json.load(f).get('users', [])
                log.info(f"✓ Loaded {ul_path}  ({len(users)} user(s))")
                break
            except Exception as e:
                log.warning(f"⚠ {ul_path} error: {e}")

    # ── BATCH mode ──────────────────────────────────────────────────────────
    if users:
        cookie_string = config.get('cookie_string')
        results = []
        grand_start = time_module.time()
        for i, u in enumerate(users, 1):
            username = u.get('username', '')
            password = u.get('password', '') or config.get('password', '')
            log.info(f"\n{'#' * 70}")
            log.info(f"# [{i}/{len(users)}]  {username}")
            log.info(f"{'#' * 70}\n")
            ok = run_quizzes_for_user(
                username=username,
                password='cookie-auth' if cookie_string else password,
                config=config, start_time=time_module.time())
            results.append((username, ok))

        total_elapsed = time_module.time() - grand_start
        h, rem = divmod(int(total_elapsed), 3600)
        m, s   = divmod(rem, 60)
        total_str = f"{h}h {m}m {s}s" if h else f"{m}m {s}s" if m else f"{s}s"
        log.info(f"\n{'=' * 70}")
        log.info(f"BATCH COMPLETE — {len(results)} user(s)  |  total time: {total_str}")
        for username, ok in results:
            mark = f"{Fore.GREEN}✓{Style.RESET_ALL}" if ok else f"{Fore.RED}✗{Style.RESET_ALL}"
            log.info(f"  {mark}  {username}")
        log.info("=" * 70)
        return

    # ── SINGLE-USER mode ────────────────────────────────────────────────────
    username = config.get('username') or ''
    while not username.strip():
        username = input("Username: ").strip()
        if not username:
            log.error(f"{Fore.RED}✗ Username cannot be empty{Style.RESET_ALL}")

    cookie_string = config.get('cookie_string')
    password = 'cookie-auth' if cookie_string else (config.get('password') or getpass.getpass("Password: "))

    try:
        run_quizzes_for_user(username=username, password=password, config=config)
    except KeyboardInterrupt:
        log.warning(f"\n{Fore.YELLOW}⚠ Interrupted{Style.RESET_ALL}")
        sys.exit(1)


if __name__ == "__main__":
    main()
