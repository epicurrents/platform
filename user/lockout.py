"""One failure budget for every surface that checks an account's password or second factor.

Three places verify an account's credentials: the login form, keyed on the
username typed into it; the login code prompt, keyed on the account the
password step identified; and step-up confirmation (:mod:`user.stepup`), keyed
on the signed-in account. Each has its own lockout — ten failures per five
minutes at login and at the code prompt, five at step-up — and with separate
counters an attacker holding a session could spend every budget on one account
and get fifteen password guesses where either surface alone allows ten. So a
step-up failure charges the counter of the credential that failed as well as
its own, a wrong code at the login prompt charges step-up too, and step-up
refuses while the login form is locked for the account's username: the login
threshold bounds the total.

A wrong password at the login form deliberately does not charge step-up. The
login form is open to anyone, and step-up's threshold is the lower one, so
charging it would let a stranger lock a superuser out of confirming a
rollback with five anonymous guesses; honouring the login lockout instead
gives a stranger nothing beyond the login lockout they could always cause.

A success clears only the counters of the credentials it proved. Clearing more
would reopen the gap from the other side: an attacker who knows the password
but not the second factor could otherwise sign in with the password between
batches of guessed codes and start every batch with a fresh budget.

Each counter is incremented atomically (``cache.add`` then ``cache.incr``) so
concurrent failures cannot overwrite each other's count, which a
read-modify-write ``get`` / ``set`` pair allowed: ten parallel wrong passwords
all read the same count and each wrote back one more than it.

The second factor's counter is stricter than the others, because who reaches it
already holds the password or a session and is the only one guessing. Three of a
million codes are valid at any moment, so a fixed five-minute lockout allowed
2,880 guesses a day, about one chance in four of a hit within a month. Its
failures are therefore remembered for a day rather than five minutes, which
otherwise let nine guesses per window go on for ever, and each lockout lasts
twice as long as the one before, up to :data:`CODE_LOCKOUT_MAX_SECONDS`, until
a day has passed without one. The holder's own sign-in does not shorten the
next: a daily one would hand the guesser a fresh run of short ones. Each one is logged as ``auth.2fa_lockout`` and mailed to the account's holder. The
password's lockout stays short: anyone can cause that one, so letting it grow
would let a stranger keep the holder out.

The keys match the ones the login endpoint has always used, so a lockout set
before this module existed is still honoured.
"""

import hashlib
import logging
import math
import time

from django.core.cache import cache

from epicurrents.security_log import log_security_event

logger = logging.getLogger(__name__)

#: Failures, on any surface, before the login form refuses the username.
LOGIN_MAX_ATTEMPTS = 10
#: Failures, on any surface, before step-up confirmation refuses the account.
STEPUP_MAX_ATTEMPTS = 5
#: The login and step-up lockouts, and the counters leading up to them, last this long; so does the first of a run of
#: second-factor lockouts.
LOCKOUT_SECONDS = 5 * 60
#: The longest a second-factor lockout grows to.
CODE_LOCKOUT_MAX_SECONDS = 4 * 60 * 60
#: How long a wrong second-factor code counts, and how long after a lockout the next one still doubles it.
CODE_MEMORY_SECONDS = 24 * 60 * 60


def username_key(username: str) -> str:
    """The cache-key form of a username: a SHA-256 of its stripped, lower-cased text, never the text itself."""
    return hashlib.sha256(username.strip().lower().encode()).hexdigest()


def login_keys(key: str) -> tuple[str, str]:
    """``(attempt_key, lockout_key)`` for the login counter of a hashed username."""
    return f"login_attempts:{key}", f"login_lockout:{key}"


def login_2fa_keys(user_pk: int) -> tuple[str, str]:
    """``(attempt_key, lockout_key)`` for the login code prompt's counter of an account."""
    return f"login_2fa_attempts:{user_pk}", f"login_2fa_lockout:{user_pk}"


def login_2fa_run_key(user_pk: int) -> str:
    """The key counting an account's second-factor lockouts, forgotten a day after the last one ends or with the factor."""
    return f"login_2fa_lockouts:{user_pk}"


def stepup_keys(user_pk: int) -> tuple[str, str]:
    """``(attempt_key, lockout_key)`` for the step-up counter of an account."""
    return f"stepup_attempts:{user_pk}", f"stepup_lockout:{user_pk}"


def _count(counter_key: str, timeout: int) -> int:
    """Add one to a counter that expires ``timeout`` seconds after its first count; return the new value."""
    cache.add(counter_key, 0, timeout=timeout)
    try:
        return cache.incr(counter_key)
    except ValueError:
        # The key expired between the add and the incr. Starting again at one
        # is the right answer: the window it belonged to has closed.
        cache.add(counter_key, 1, timeout=timeout)
        return 1


def _increment(attempt_key: str, lockout_key: str, threshold: int) -> int:
    """Count one failure on a counter and lock it once ``threshold`` is reached; return the new count."""
    attempts = _count(attempt_key, LOCKOUT_SECONDS)
    if attempts >= threshold:
        cache.set(lockout_key, 1, timeout=LOCKOUT_SECONDS)
        cache.delete(attempt_key)
    return attempts


def _charge_second_factor(user) -> int:
    """Count one wrong second-factor code, and lock, log and mail at the threshold; return the new count."""
    attempt_key, lockout_key = login_2fa_keys(user.pk)
    attempts = _count(attempt_key, CODE_MEMORY_SECONDS)
    if attempts < LOGIN_MAX_ATTEMPTS:
        return attempts
    if not cache.add(lockout_key, int(time.time()) + LOCKOUT_SECONDS, timeout=LOCKOUT_SECONDS):
        # Of two parallel wrong codes only one sets the lock, so the run counts one lockout for the two.
        return attempts
    run_key = login_2fa_run_key(user.pk)
    lockouts = _count(run_key, CODE_MEMORY_SECONDS)
    seconds = min(LOCKOUT_SECONDS * 2 ** (min(lockouts, 16) - 1), CODE_LOCKOUT_MAX_SECONDS)
    # The value is when it ends, which login_2fa_wait_minutes reads.
    cache.set(lockout_key, int(time.time()) + seconds, timeout=seconds)
    cache.touch(run_key, seconds + CODE_MEMORY_SECONDS)
    cache.delete(attempt_key)
    log_security_event("auth.2fa_lockout", actor_id=user.pk, lockouts=lockouts, lockout_seconds=seconds)
    _mail_code_lockout(user.pk, seconds // 60)
    return attempts


def _mail_code_lockout(user_pk: int, minutes: int) -> None:
    """Queue the mail that tells the holder; an unreachable broker does not turn the refusal into a 500.

    At once and not on commit: a refusal raised inside a transaction rolls it back, and the mail would go with it. It
    depends on nothing the transaction writes.
    """
    from user.tasks import send_code_lockout_email

    try:
        send_code_lockout_email.delay(user_pk, minutes)
    except Exception:
        logger.exception("Could not queue the second-factor lockout mail for account %s", user_pk)


def login_locked(key: str) -> bool:
    """Whether the login form currently refuses the hashed username ``key``."""
    return bool(cache.get(login_keys(key)[1]))


def stepup_locked(user) -> bool:
    """Whether step-up confirmation currently refuses ``user``: its own lockout, or the login lockout of its username."""
    return bool(cache.get(stepup_keys(user.pk)[1])) or login_locked(username_key(user.get_username()))


def login_2fa_locked(user_pk: int) -> bool:
    """Whether the login code prompt currently refuses the account."""
    return bool(cache.get(login_2fa_keys(user_pk)[1]))


def login_2fa_wait_minutes(user_pk: int) -> int:
    """Whole minutes until the second-factor lockout ends, at least one."""
    ends = cache.get(login_2fa_keys(user_pk)[1]) or 0
    return max(1, math.ceil((ends - time.time()) / 60))


def code_lockout_message(user_pk: int) -> str:
    """What a refusal under the second-factor lockout says, on every surface that answers with one."""
    minutes = login_2fa_wait_minutes(user_pk)
    return f"Too many wrong codes. Try again in {minutes} minute{'' if minutes == 1 else 's'}."


def record_login_failure(username: str) -> int:
    """Count a wrong password at the login form; return the login counter's new value.

    Only the login counter: step-up honours its lockout instead of sharing its
    count (see the module docstring).
    """
    return _increment(*login_keys(username_key(username)), LOGIN_MAX_ATTEMPTS)


def record_code_failure(user) -> int:
    """Count a wrong code at the login code prompt or an enrolment's confirmation; return the code counter's new value.

    Also charges the account's step-up counter, where the same second factor is
    guessed.
    """
    attempts = _charge_second_factor(user)
    _increment(*stepup_keys(user.pk), STEPUP_MAX_ATTEMPTS)
    return attempts


def record_stepup_failure(user, *, second_factor: bool) -> int:
    """Count a failed step-up confirmation; return the step-up counter's new value.

    Also charges the counter of the surface that guards the credential that
    failed: the login counter under the account's own username for a password,
    the login code prompt's for a second factor.
    """
    attempts = _increment(*stepup_keys(user.pk), STEPUP_MAX_ATTEMPTS)
    if second_factor:
        _charge_second_factor(user)
    else:
        _increment(*login_keys(username_key(user.get_username())), LOGIN_MAX_ATTEMPTS)
    return attempts


def clear_login(username: str) -> None:
    """Forget the login counter and lockout for ``username``, after that username's password was proven."""
    for cache_key in login_keys(username_key(username)):
        cache.delete(cache_key)


def clear_login_2fa(user_pk: int) -> None:
    """Forget the second factor's counter and lockout, once the factor was proven. The run of lockouts stands."""
    for cache_key in login_2fa_keys(user_pk):
        cache.delete(cache_key)


def forget_login_2fa(user_pk: int) -> None:
    """Forget everything counted against the second factor, the run of lockouts included, once an operator removed it."""
    clear_login_2fa(user_pk)
    cache.delete(login_2fa_run_key(user_pk))


def clear_stepup(user_pk: int) -> None:
    """Forget the step-up counter and lockout, after a step-up confirmation passed in full."""
    for cache_key in stepup_keys(user_pk):
        cache.delete(cache_key)
