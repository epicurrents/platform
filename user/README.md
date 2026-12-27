# user

The custom `User` model and the session-based authentication API. Two responsibilities, intentionally small:

- Own the `AUTH_USER_MODEL` so future schema additions don't require a Django model swap.
- Serve the API endpoints for login, logout, profile, password change, password reset, user search, and group listing.

Permission tiers (`is_staff` / `is_superuser`) live on the model but the rules for *when* to require each are in [epicurrents/README.md](../epicurrents/README.md#permissions) — they apply across every app, not just here.

## Model

### `User`

Subclass of Django's `AbstractUser` with one extra field. Lives in `user_user` (Django's standard `<app>_<model>` table-name convention). The subclass exists for one reason: setting `AUTH_USER_MODEL = "user.User"` from day one means that adding a profile field (avatar, locale, signature key, anything) later is a regular Django migration rather than a notoriously painful model-swap operation.

`is_staff` and `is_superuser` are the platform-wide access tiers:

| Tier | Meaning |
|---|---|
| `is_staff` | Admin-level read access — dashboards, batch operations, anything that requires visibility across all users' data. |
| `is_superuser` | Destructive / irreversible actions (epoch generation with `--clear`, future data-deletion flows). Strict subset of staff: anything a superuser can do, a staff user should also be able to do or see in read-only form. |

Use these directly when staff vs superuser expresses the distinction.

`email_self_asserted` is true when the address was last written by the account holder through `PATCH /me` rather than by an operator. Nothing verifies an address a user types, so such an address never links an external login by verified email; see [provisioning policy](#external-login-openid-connect). An operator setting the address clears it.

### `ExternalIdentity`

Links a `User` to an account at an external OpenID Connect provider. One user may have several (password plus one or more providers). Uniqueness is the `(provider, issuer, subject)` triple — `subject` (the OIDC `sub` claim) is the opaque, pairwise pseudonymous identifier the provider issues, unique only within an issuer. `email` / `email_verified` are cached for display and for the verified-email linking policy; the link works without them. See [External login (OpenID Connect)](#external-login-openid-connect) for how rows are created and consumed.

### `TwoFactorCredential`

A user's TOTP second factor, one-to-one with `User`. Fields: `secret` (base32), `confirmed_at`, `last_counter`, `backup_codes` (a list of SHA-256 hashes), `created_at`. See [Two-factor authentication](#two-factor-authentication-totp) for the flow and the reasoning.

It is a separate model rather than fields on `User` for two reasons. Every write to `User` serialises all of that model's concrete fields into `ObjectChangeLog`, so a secret living there would ride along on every unrelated profile edit. And keeping it separate leaves the secret out of `UserOut` and `AccountOut` by construction rather than by remembering to exclude it.

Both `secret` and `backup_codes` are registered with `register_masked_fields` and `register_subject_pii` in `UserConfig.ready`.

### `Affiliation`

Marks an auth group as an [affiliation](#affiliations). Holds the group and nothing else.

### `UserAgreement` and `UserAgreementAcceptance`

One published version of the deployment's [user agreement](#user-agreement) (`version`, `text`, its SHA-256 `digest`, `reaccept`, `published_at`), and an account's acceptance of one (`user`, `agreement`, and the agreement's `version` and `digest` repeated, `accepted_at`). An acceptance goes with the account; a version that has been accepted is protected from deletion. Neither is ever edited, and rollback is refused for both.

### `UserPreference`

A client's settings for one user, stored as an opaque JSON blob under a `scope` string. One row per `(user, scope)`, enforced by a uniqueness constraint.

The platform does not interpret `values` — it is a flat map of setting names to primitive values whose meaning belongs entirely to the client that wrote it. Keeping it opaque is the point: the viewer gains a user-definable setting and nothing here changes. The write endpoint still constrains the *shape* (setting-path-looking keys, primitives or short flat lists as values, bounded counts and lengths), because the blob is user-supplied, is rewritten on every settings change, and every version of it lands in the permanent audit trail. Without those bounds the field would be general-purpose storage with an unbounded change log behind it.

Today's only scope is `viewer`, written by the Epicurrents viewer's settings-backend client. Annotators do not always work from the same machine, so the viewer's own storage — session storage, plus local storage when the settings cookie is on — is the wrong place for a preference like the chosen montage to live alone. The viewer reads the account copy on top of the device copy at startup (account wins: a setting changed on another machine should be found that way here) and writes changes back with a short debounce. The platform SPA turns this on by passing `userSettingsBackend` in the viewer setup object, and only for a signed-in session; see `VIEWER_USER_SETTINGS_PATH` in [frontend/src/lib/viewerConfig.ts](../frontend/src/lib/viewerConfig.ts).

**Known limitation.** The accepted value shape (primitive, or a short flat list of primitives) is narrower than what the viewer declares as user-definable. `eeg.trends.aeeg.derivationColors` is declared `Object` and holds a map of derivation id to colour, which this endpoint rejects; the viewer's client drops such a value before sending rather than letting one setting fail the whole write, so that setting stays device-local. Nothing writes it through the settings mutation today, so this is latent. Widening the contract means letting caller-chosen key names into an audited field, which is the thing the shape check exists to prevent — worth a deliberate decision rather than a quiet relaxation.

`values` is registered for GDPR Art. 17 erasure in `UserConfig.ready`. It should never carry personal data and the endpoint's shape check makes that unlikely, but a client is free to name a setting badly and the audit trail keeps every version forever, so registering it is the cheaper side of the trade.

## API

Mounted at `/api/v1/user/`. Full request/response detail in [api/v1/ninja.py](api/v1/ninja.py).

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/login` | Authenticate with username + password. Answers `{ authenticated, two_factor_required, user }`; opens a session cookie only when no second factor is owed. Rate-limited per username. |
| `POST` | `/login/2fa/setup` | Enrol from the pending-login state, for an account that a `TWO_FACTOR_REQUIRED_*` setting obliges to hold a factor it has not got yet. |
| `POST` | `/login/2fa` | Verify a TOTP or backup code against the login this session started, and open the session. Same envelope. |
| `POST` | `/logout` | Destroy the current session. Needs the CSRF token when there is one. |
| `GET` | `/me/2fa` | The caller's second-factor state: `{ enabled, confirmed_at, backup_codes_remaining }`. |
| `POST` | `/me/2fa` | Begin enrolment. Requires the caller's password; returns `{ secret, provisioning_uri }` and leaves the credential unconfirmed. |
| `POST` | `/me/2fa/confirm` | Activate a pending enrolment with a code from the authenticator. Returns the recovery codes, the only time they are shown. |
| `POST` | `/me/2fa/backup-codes` | Discard the caller's unused recovery codes and issue a fresh set. [Step-up](#security-mechanisms) (`password`, `totp_code`). |
| `POST` | `/me/2fa/disable` | Remove the caller's second factor. [Step-up](#security-mechanisms) (`password`, `totp_code`); a half-finished enrolment takes the password alone. |
| `GET` | `/agreement` | The [user agreement](#user-agreement) as currently shown, and the caller's acceptance of it. Readable without a session. |
| `POST` | `/agreement/accept` | Accept the version shown, named by `version`; 409 when a newer one was published meanwhile. Returns `UserOut`. |
| `GET` | `/me` | Auth-state probe: always HTTP 200 with `{ authenticated, user }` — `user` is the serialized profile when signed in, `null` otherwise. Returning logged-out as a 200 rather than a 401 keeps the SPA's per-boot probe out of the console error stream. |
| `PATCH` | `/me` | Update `email`, `first_name`, or `last_name`. Changing `email` needs [step-up](#security-mechanisms) (`password`, plus `totp_code` when a factor is enrolled), because the address is where a reset link goes. |
| `POST` | `/me/change-password` | Change the current password. Keeps the session alive via `update_session_auth_hash`. |
| `POST` | `/reset-password` | Request a password reset link by email. Rate-limited per email address. |
| `POST` | `/reset-password/confirm` | Validate a reset token and set a new password. |
| `GET` | `/search?q=...` | Search active users by username / first name / last name. Used by sharing flows. Returns up to 20 matches; `q` must be at least 2 chars. Staff and superusers only when `USER_SEARCH_REQUIRES_STAFF` is on. |
| `GET` | `/groups` | List the Django groups an `AccessRight` may target, leaving out [dedicated groups](#dedicated-groups). |
| `GET` | `/preferences?scope=viewer` | The caller's stored client settings for that scope, as `{ revision, scope, settings }`. An unknown scope is not an error — it yields an empty map and an empty `revision`, which is what a client that has never saved anything should see. |
| `PUT` | `/preferences?scope=viewer` | Replace the caller's stored settings for that scope. The whole map is replaced rather than merged: the client owns the settings and sends a complete snapshot, so merging would resurrect settings the user has since cleared. Rejects keys that do not look like `<module>.<field>` setting paths, values that are not primitives or short flat lists of them, and blobs over 16 KiB serialized. The total-size cap is the bound that matters: the per-field limits multiply out to tens of megabytes, and every accepted blob is written to `ObjectChangeLog` twice (before and after state) and kept forever. A body carrying `revision` is a conditional write: it is refused with 409 unless the stored settings are still at that revision, the empty string standing for none stored. A document scope takes only conditional writes and refuses one without `revision` with 400, since a client rewriting a document blindly would add a full copy to the audit trail on each write. A document scope takes one structured document in place of the map; see the note below the table. |
| `GET` | `/auth-config` | Public list of external login providers the SPA should offer. Empty when OIDC is disabled. |
| `GET` | `/oidc/{provider}/start` | Begin the OIDC redirect flow. 404 when OIDC is disabled. |
| `GET` | `/oidc/{provider}/callback` | Complete the OIDC flow, open a session, and redirect back to the SPA. |

**Document scopes.** A scope listed in `_PREFERENCE_DOCUMENT_SCOPES` in [api/v1/ninja.py](api/v1/ninja.py) holds one structured document instead of a settings map: the viewer's montage definitions, under `viewer-montages`, are the one today. Its keys are the client's own field names and its values nest, so the settings-map rules do not apply. Only its shape is bounded: a positive integer `version` naming the document's format, nesting at most ten levels deep, at most 1000 items in any list or object, strings and keys as long as a setting's, and a size cap per scope (64 KiB for the montages). A client setting that needs structure becomes a further document scope rather than a model of its own, so it needs no migration and inherits the row's erasure and export registrations. The cap is the same trade as the map's, because every version reaches the audit trail twice, so a document scope is for data a user creates deliberately and saves rarely, never for something rewritten on every interaction.

### `UserOut` payload shape

| Field | Notes |
|---|---|
| `id`, `username`, `email`, `first_name`, `last_name` | Standard. |
| `is_staff`, `is_superuser` | Both exposed so the frontend can gate UI elements. The auth store derives `isStaff` (true when either flag is set) and `isSuperuser` (true only when `is_superuser`). |
| `is_2fa_enabled` | Whether a confirmed second factor gates this account's password login. An unconfirmed enrolment reads as `false`. |
| `roles` | Project-supplied roles the user inherits through group membership, keyed by the role key the active project registered (e.g. a teaching project's `course_role` → `["instructor"]`). Read through the [project-role registry](#project-roles) — the user app imports no project. Empty map when the deployment defines no roles. |
| `affiliations` | Names of the [affiliations](#affiliations) the account belongs to. `UserOut` describes the caller only, so this reaches the account holder and no one else. |
| `agreement_required` | True while the account has not accepted the binding version of the [user agreement](#user-agreement). |
| `external_provider` | Display name of the identity provider this account signs in through, or `null`. Set only for an account that also has no local password; see [Externally authenticated accounts](#externally-authenticated-accounts). The profile page reads it to decide whether to render a change-password form at all. |

`UserSearchOut` is a smaller shape returned by `/search`: `id`, `username`, `first_name`, `last_name`. No `email` is exposed (it's PII that doesn't need to leak through search auto-complete). The search is also the one surface that turns a user id, which annotation and grant responses carry, into a name: `USER_SEARCH_REQUIRES_STAFF` (default off) answers 403 to every other account and logs the refusal as `permission.denied`, for a deployment whose workflows keep the parties to a case unnamed and whose users share nothing through the platform's dialogs.

## Account administration

Mounted at `/api/v1/user/admin/`, implemented in [api/v1/accounts.py](api/v1/accounts.py). This is the in-app replacement for the Django admin's user and group forms.

Replacing the admin beat the two alternatives — an IP allowlist in front of it, or wiring it into an audited scope. Instrumenting means two mechanisms kept correct forever against one surface that inherits correctness: a second middleware beside the load-bearing `_API_PATH_RE`, which must not be widened because it would also open a scope for every admin CSS request, plus explicit `record_*_change` calls for the admin's bulk actions, which use `QuerySet.update()` / `delete()` and bypass the signals in any scope. The admin also ran Django's model-level permissions in parallel with the `_require_staff` / `_require_superuser` and `AccessRight` checks everything else uses.

Living under `/api/v1/` is the point. The path matches `_API_PATH_RE`, so every request opens an audited context, every model write inside it lands on the hash chain, and session writes pass the CSRF chokepoint — none of which happened for the same operations through `/admin/`.

The client is the SPA's four `/admin/` routes, reached from the user menu in the nav bar. Staff read and superusers write, which the frontend presents rather than re-decides — see [frontend/README.md → Administration](../frontend/README.md#administration) for what each view holds and the traps a client hits, chiefly the padded role map.

The one endpoint below with no client is `PUT /admin/groups/{id}/members`. Both membership endpoints take a whole-membership replacement, and building that from the group side means listing every user against a roster this API caps — so members past the cap would be dropped by an operator who never saw them. The SPA sets membership from the account side only, where the list being replaced is the group list and is never paged. The endpoint stays for scripted callers, which can page the roster themselves.

| Method | Path | Access | Purpose |
|---|---|---|---|
| `GET` | `/admin/accounts?q=&limit=&offset=` | Staff | List accounts, inactive ones included. `limit` is capped at 500. |
| `GET` | `/admin/accounts/{id}` | Staff | One account, with group membership and project roles. |
| `POST` | `/admin/accounts` | Superuser | Create an account, by invitation unless a password is supplied. Step-up (`current_password`, `totp_code`). `is_superuser: true` answers 403 ([superusers from a shell](#superusers-are-managed-from-a-shell)). Answers `invitation_sent`. |
| `PATCH` | `/admin/accounts/{id}` | Superuser | Edit account fields. Username is not editable; roles belong to groups. Step-up when `is_staff` or `email` changes, or the account is activated. A change to `is_superuser`, and to another superuser's `is_active` or `email`, answers 403. |
| `POST` | `/admin/accounts/{id}/password` | Superuser | Set another account's password. Step-up; 403 on another superuser's account, 409 on the caller's own account and on an externally authenticated one. |
| `POST` | `/admin/accounts/{id}/invite` | Superuser | Send the set-password invitation again. Refused once the account has a password of its own, and with 403 for another superuser. Answers `{status, invitation_sent}`. |
| `DELETE` | `/admin/accounts/{id}/2fa` | Superuser | Remove an account's second factor, for a lost authenticator. Step-up in the body; 409 on the caller's own account, 403 on another superuser's. See [Two-factor authentication](#two-factor-authentication-totp). |
| `PUT` | `/admin/accounts/{id}/groups` | Superuser | Replace one account's group membership. Step-up when it adds a group. |
| `GET` | `/admin/groups` | Staff | Groups with member and grant counts, their project roles, and `dedicated_to` naming the feature that owns a [dedicated group](#dedicated-groups). |
| `POST` | `/admin/groups` | Superuser | Create a group, or with `affiliation: true` an [affiliation](#affiliations). |
| `PATCH` | `/admin/groups/{id}` | Superuser | Rename a group and/or set its [project roles](#project-roles); a role that does not apply to the group's kind answers 409. Step-up when a role is set to a value. |
| `DELETE` | `/admin/groups/{id}` | Superuser | Delete a group or an affiliation, refused while grants target it and for a group another feature owns. |
| `PUT` | `/admin/groups/{id}/members` | Superuser | Replace one group's membership. Step-up when it adds a member. |
| `GET` | `/admin/roles` | Staff | Project-supplied roles this deployment defines, each with the `group_kind` it applies to. |

Six rules the surface enforces, each of which has a test that fails without it:

- **No account deletion.** [`erase_user`](#account-erasure-gdpr-art-17) is the only sanctioned path, because it unlinks owned recording and media files — something FK cascade never does. A CRUD delete would strand PHI on disk exactly as the admin's delete button did.
- **Superusers are managed from a shell.** No request makes or unmakes a superuser, or deactivates, reactivates, re-invites, sets the password of or changes the email of a superuser other than the caller; each answers 403 and logs `permission.denied` with `permission=superuser_management`. See [superusers from a shell](#superusers-are-managed-from-a-shell).
- **The last active superuser cannot deactivate themself.** Writes here are superuser-only, so that change would lock every operator out of account administration; the way back in is a management command on the host, which needs shell access the operator may not have at that moment. Refused with a 409.
- **A group with live `AccessRight` rows cannot be deleted.** The rows would cascade away with it, revoking access for everyone in the group at once and leaving no record of what was withdrawn. The refusal reports the count, and `GET /admin/groups` carries it so the answer is visible before the attempt.
- **Passwords go through `AUTH_PASSWORD_VALIDATORS`.** Otherwise an operator-set password would face a lower bar than one a user sets for themselves.
- **A write that could hand someone a way in needs step-up.** Without it a stolen superuser cookie was a permanent account: reset the caller's own second factor, set a new password, or create an account, all without proving a credential. An invitation counts: the caller types the address its link goes to. The writes marked above call `confirm_step_up` with the caller's own credentials. The fields are `password` and `totp_code` everywhere except account creation, where `password` is already the new account's and the caller's is `current_password`. Setting a password or resetting the second factor on the caller's own account is refused with 409, since the profile flows cover that and ask for the current credential. Removals, deactivation, renames and no-op edits need nothing; adding group members does, because a group carries grants and roles added after the membership. Each of these writes also emits an `admin.*` security event (taxonomy in [epicurrents/security_log.py](../epicurrents/security_log.py)).

Setting a password deliberately does **not** flush the account's sessions. An operator setting a password is usually helping somebody back in rather than responding to a compromise, and signing them out of a viewer session mid-review is its own harm. For a compromise, deactivate the account — that does end its sessions.

### Superusers are managed from a shell

The maintenance tab's second-superuser rule (`REMOTE_UPDATE_SECOND_SUPERUSER`) counts superusers. Through this API one superuser could mint a second superuser, or take over another's account by changing its address or password, and vote with it (review finding 3b-03). So the API leaves superusers alone, and [manage.py superuser](management/commands/superuser.py) does it, by whoever holds a shell on the host:

```bash
scripts/manage.sh superuser list
scripts/manage.sh superuser promote <username>
scripts/manage.sh superuser demote <username>
scripts/manage.sh superuser deactivate <username>
scripts/manage.sh superuser activate <username>
scripts/manage.sh superuser set-email <username> <address>
scripts/manage.sh superuser set-password <username>
scripts/manage.sh superuser reset-2fa <username>
```

Every action but `list` and `promote` takes a superuser; an ordinary account is managed through the API. `demote` and `deactivate` refuse to leave no active superuser, `deactivate` ends the account's sessions, `set-password` prompts twice, runs the password validators and refuses an externally authenticated account, and `reset-2fa` removes the second factor. `promote` takes the account without its credentials: the password becomes unusable, the second factor and any linked external login are removed and the sessions end, because a superuser who prepared the account through the API could have set them, or linked a login they hold by pointing the account's address at it. It prints the address resets go to, and the operator sets the password with `set-password`. A refusal or a no-op, such as promoting a superuser or setting the address an account already has, records nothing; each write opens an audited scope (`user.superuser.<action>`, interface `command`) and emits `admin.superuser_changed`. The cost is accepted: demoting a rogue superuser takes a shell. A superuser still edits their own account through the API and their profile, and names and groups of any account stay on the API, as does the second factor of an ordinary account. Removing another superuser's second factor answers 403: with the account's address or the mail relay in reach, it was the last step of a takeover.

### Creating an account by invitation

`password` on `POST /admin/accounts` is optional, and omitting it is the ordinary way to add someone. The account is created with an unusable password and `send_welcome_email` mails a set-password link, so the credential is chosen by the person who will use it and passes through nobody — where an operator-set password has to be conveyed out of band, which is where it gets written down.

`email` becomes required in that case, because the invitation is the only way into the account. An invitation to an address the account does not have goes nowhere and leaves an account nobody can sign in to, with nothing reporting it.

The link is Django's password-reset token, carrying `PASSWORD_RESET_TIMEOUT` (three days) and the `welcome=1` marker that changes what the page says on a dead link — a person who has never signed in cannot "request a new one", so they are told who to ask. Reusing that token rather than adding a second type keeps one expiry and one set of invalidation rules; the resend action is what covers the person who was away for the three days.

`POST /admin/accounts/{id}/invite` is that resend, audited as `user.account.invite.resend`. It refuses an account that already has a password, which otherwise makes this a way for an operator to mail a password link to anyone on the roster — a request that belongs to the account holder, through password reset. It also refuses a deactivated account, an account with no address, and an externally authenticated one.

`AccountOut.is_invite_pending` says whether the account is in that state, and the account page shows the resend control only when it is.

Neither creation nor resend queues the task when the deployment has no mail backend outside development (`mail_deliverable` in [tasks.py](tasks.py)), and both say so: `invitation_sent: false` on the creation response, `{"status": "not_sent", "invitation_sent": false}` from the resend. The console backend would otherwise print the live link and the address to the worker log.

The task takes a primary key and mints the token at send time, for the reason the reset task does: the broker persists its queue to an append-only file, so a rendered link would sit on disk with a live token beside the recipient's address until a rewrite that a quiet deployment may not do for months. Contract test in [tests/test_invite_flow.py](tests/test_invite_flow.py).

### Externally authenticated accounts

An account provisioned through OIDC has an unusable password on purpose: its access is decided by the tenant (`tid`) claim and the email-domain allowlist in [oidc.py](oidc.py), and a local password on it answers to neither. Four surfaces could put one there, and all four refuse — `request_password_reset` sends no link, `POST /me/change-password` and `POST /admin/accounts/{id}/password` answer 409 naming the provider, and the invitation is never sent.

**`has_usable_password()` is not the discriminator**, which is the trap to know before touching any of them. An invited account has an unusable password too, until the person follows the link — so that test refuses exactly the accounts the invitation exists to serve. `is_externally_authenticated` in [identity.py](identity.py) is the single decision site, and it asks two things: the account holds an `ExternalIdentity` row, *and* it has no usable password.

The second half is what separates the two ways an account comes to hold an identity. An account linked to a provider by verified email (`OIDC_LINK_BY_VERIFIED_EMAIL`) keeps the password it already had, and that password login exists either way — refusing it a reset takes away a recovery path without closing anything, since nothing new is bypassed by restoring a credential the account already uses. So it stays a local account for all four purposes, and only a provider-provisioned one is refused.

The reset refusal answers `ok` like every other outcome and consumes the rate limit the same way, so nothing about it reaches the caller; it records `auth.password_reset_refused_external` in the security log instead. Where one address is shared by an external and a local account, the local one still gets its link.

All of this is inert while `OIDC_ENABLED` is off, which is why [tests/test_external_identity_gate.py](tests/test_external_identity_gate.py) pins it: nothing here can be noticed by using a deployment as it is configured today, and it goes live on the day an operator turns the flag on.

### Group membership and the audit trail

Membership is the one operation here the audit signals cannot see. `activity/signals.py` receives `post_save` / `pre_delete`; `groups.set()` emits `m2m_changed`, and the M2M rows are not concrete fields on the user, so they never reach `serialize_instance` either. Left alone, the most consequential thing this surface does would be the one thing that left no trace.

Both membership endpoints therefore call `record_modify_change` explicitly, with a digest of the resulting membership in `extra_payload` ([audit_digests.py](audit_digests.py)). The digest is mixed into the row's `after_hash`, so editing the M2M table directly and then editing the stored digest to match still breaks chain verification. `verify_derived_state` catches the direct edit on its own.

The digest is taken over group **primary keys**, not names. Groups can be renamed through this surface and nothing in the platform gates on a group's name, so a name-based digest would recompute differently after any rename and report every historical membership row as tampered.

`PUT /admin/groups/{id}/members` writes one audit row per *affected account* rather than one for the group. `erase_subject` reaches audit rows through their target, so a single row targeting the group would put one account's membership history beyond the reach of every other account's erasure request. Accounts whose membership is unchanged get no row.

## Project roles

A project may give groups a meaning core knows nothing about — an instructor / student distinction in a teaching project, say. Roles ride on **groups**: each group carries at most one role per provider, and a user holds whatever roles their groups carry. Membership is therefore the single assignment mechanism (managed through this surface, with explicit audit), one user can hold several roles through several groups, and a per-course group can both receive access grants and mark its members' role in that course.

[roles.py](roles.py) is the extension point: a project registers a `RoleProvider` from its `AppConfig.ready()` giving a key, a label, the accepted `(value, label)` choices, a batched group reader and a group writer.

```python
from user.roles import RoleProvider, register_role_provider

register_role_provider(
    RoleProvider(
        key="course_role",
        label="Course role",
        choices=tuple(GroupRole.ROLE_CHOICES),
        read_groups=_read_group_roles,  # Sequence[Group] -> {group_pk: role}
        write_group=_write_group_role,  # (Group, value | None) -> None
    )
)
```

Core calls the registry when serialising a user (`roles` on `UserOut` / `AccountOut`, the union over their groups) and when serialising or editing groups (`roles` on `GroupDetailOut`; `PATCH /admin/groups/{id}` carries a `roles` map, where a write outside the provider's declared choices is refused with a 400 before the provider is called and an explicit `null` clears the role). `read_groups` takes the groups of interest in one call so a roster page costs one provider query, not one per group. A provider that raises on read is reported as empty rather than propagating — a project whose role table has not migrated yet should not turn every user lookup into a 500.

`roles` in a group PATCH is a partial map: an absent key is left alone, so a client that does not know a project's role exists cannot clear it. There is no per-account role write — assigning a role is a membership change.

A provider applies to ordinary groups unless it sets `group_kind` to a kind of [dedicated group](#dedicated-groups), and then it applies to groups of that kind only. Setting a role on a group it does not apply to raises `RoleNotApplicable` in `write_group_role`, which the endpoint answers with a 409 before asking for step-up; clearing one is allowed anywhere, so a role that predates a group's kind can go. `/admin/roles` serves `group_kind`, and the group form renders the selectors whose kind matches the group's `dedicated_to.kind`. Affiliations are the kind this exists for.

## User agreement

A deployment can require every account to accept its user agreement before using anything else. Nothing happens until it publishes one, and the text is the deployment's own, never part of the repository: a project ships a template, and the operator fills in a copy outside the history and publishes it from the host.

```sh
docker compose exec -T web python manage.py publish_agreement --label 2026-11 < local/user-agreement.md
```

**Every version is kept.** `publish_agreement` stores the text with its digest, and an acceptance points at the version it accepted and repeats its label and digest, so what each account agreed to stays provable after later versions and travels with the database backups. A label is published once; a change is a new label. The run is audited under `user.agreement.publish` with the row's id and the digest, not the label an operator typed.

**The binding version** is the latest one published with `reaccept` set, which is the default. An account must have accepted it, or a version published after it. `--no-reaccept` publishes a correction: it is the text shown from then on, a new account accepts it, and an account that accepted the version it corrects is not asked again. That is for a typo or a broken link, never for a change to what anyone agreed to.

**The gate** is `AgreementGateMiddleware` in [agreement.py](agreement.py), after `AuthenticationMiddleware` and before the audit middleware, so a refusal writes no `Activity` row. It answers `403 {"code": "agreement_required"}` to every API request from a session account that has not accepted, except on the exempt routes: `GET /me`, the two agreement endpoints, `/logout`, the sign-in, second-factor, OIDC and password-reset endpoints, which replace a session rather than use it, the `DELETE` of a push subscription that signing out sends, and the operational paths in `ACTIVITY_PATH_SKIP_LIST`. A route is exempt for the methods it is registered with only, so `PATCH /me` waits for the agreement. A request without a session, whether a federated peer's, a share-token holder's or an anonymous caller's, is not gated: it has no account to accept with, and its grants decide what it reaches. A signed-in browser opening a share link is gated as its account is. Superusers are gated like everyone else. The refusal is not logged as a security event: the account is authenticated and authorised, and what it lacks is an acceptance it can give on the next page.

**A project extends it** from its `AppConfig.ready()`. `register_exempt_route(pattern, methods)` exempts an endpoint an account must reach before it accepts, such as one that signs the browser in as another account. `register_exemption(predicate)` exempts an account that is not one person's: an acceptance by an account many people share records nothing about any of them, so such an account is refused if it tries. The session remembers an acceptance and never an exemption, so an account that stops being exempt is gated on its next request.

**In the SPA**, the route guard sends an account with `agreement_required` to `/agreement` from every route that needs a session, with `?redirect=` naming where it was going, and the HTTP wrapper does the same when a request is refused, which is how a version published during a session is noticed. The page is public, so the agreement can be read before signing in.

Accepting the agreement is not consent to processing personal data. The privacy notice states the basis for each purpose, and an agreement links to it rather than repeating it.

## Confined accounts

A project that admits people on a code signs their browser in to an ordinary account, and an ordinary account may upload recordings, make datasets, search for people and rename itself. `register_confinement(name, applies_to, routes)` in [confinement.py](confinement.py), called from the project's `AppConfig.ready()`, confines the accounts `applies_to(user)` answers true for to the routes it names, each a pattern matched against the whole path with its HTTP methods:

```python
register_confinement(
    "example.session",
    is_session_account,
    [
        (r"/recordings/api/v1/[0-9A-Z]{32}(?:/file(?:/slice)?)?", ["GET"]),
        (r"/project/api/v1/sessions/[^/]+/answers", ["GET", "POST"]),
    ],
)
```

`ConfinedAccountMiddleware` answers `403 {"code": "account_confined"}` to every other API request of such an account, so a route the platform adds later is closed to it. The refusal writes no `Activity` row and logs `permission.confined_account_refused`. An account covered by two confinements reaches only what both allow.

Name an object by the shape of its hash, as above: `[^/]+` would let in the fixed routes beside it, such as `/recordings/api/v1/channel-maps`.

**Only API paths are confined.** A view a project mounts through `public_urls.py` is outside the API and has to turn such an account away itself.

**Confinement only takes away.** A named route still applies its own permission checks. The routes exempt from the [user agreement](#user-agreement) stay open, the project's own included, since a confined account has to be able to read its auth state and sign out; most of the others are for a browser with no account at all. Its frontend must not offer it the rest: a page that calls a refused route fails for the user and fills the security log.

**`applies_to` runs for every signed-in account** on each request to a route the confinement does not name, so keep it to an indexed query. It must stop answering true for an account that has become somebody's, or that person is confined with it.

## Affiliations

An affiliation is a group recording the organisation its members belong to: a hospital, a university. It is a fact about an account, not a permission, and it grants nothing. [affiliations.py](affiliations.py) holds it.

It stays a group so it reuses what groups have. Membership is managed on the account page and audited there, and core already exports it to the subject and erases it with the account, so the `Affiliation` marker holds no personal data and needs no registration of its own. Moderators managing one affiliation's members would build on the same membership.

**It grants nothing.** An affiliation registers as a [dedicated group](#dedicated-groups) of kind `affiliation` that owns itself (`dedicated_to.object_hash` is empty), so no access grant can target it and `GET /groups` leaves it out. Unlike other dedicated groups it is deleted on the account surface like an ordinary group, its marker with it.

**A group becomes one at creation or never.** `POST /admin/groups` with `affiliation: true` creates both rows in one transaction. There is no conversion, since an existing group may already carry the grants an affiliation must not. Every rollback of the marker is refused, for the same reason in both directions. The group's own deletion is another matter: `DELETE /admin/groups/{id}` removes the group and its marker together, and the activity rollback restores the `auth.Group` row from its delete record while the marker's rollback stays refused, so an affiliation rolled back comes back as an ordinary group that a grant or an ordinary role may target. The deletion is meant to be final; an operator who rolls one back should delete the group again rather than keep it. A guard on the group's own rollback would close this, and is not written: rolling back a group deletion is otherwise legitimate, and the case is one a superuser reaches on purpose.

**A project gives an affiliation a meaning** through a role scoped to it, `group_kind="affiliation"`. The teaching project marks which affiliation counts as an account's institution that way. A role meant for ordinary groups never lands on an affiliation, and an affiliation's role never lands on an ordinary group.

**Who sees it.** The account holder sees their own on `UserOut.affiliations` and the profile page, and the account surface shows it to staff. No other surface serves it.

## Dedicated groups

Some groups exist for one purpose another feature owns, and must grant nothing else. A [submission pool](../library/README.md#submission-pools)'s contributor group is the first: its members joined it to submit to one dataset, and a grant or a role on it would hand every contributor something beyond that. [dedicated_groups.py](dedicated_groups.py) is the registry: the owning app registers a resolver from its `AppConfig.ready()` with `register_dedicated_group_resolver(kind, resolver)`, where `resolver` takes group primary keys and returns a `DedicatedGroup` (`kind`, and the owner's `object_hash` and `name`) for each it owns. `dedicated_groups(ids)` answers in batch for the listings, `dedicated_group(id)` for one.

Core then refuses the three ways a group acquires meaning elsewhere, each at its own endpoint: an access grant targeting it (the dataset grant endpoint and the upload's `group_access` answer 400, and `GET /groups` leaves it out), a project role written on it unless the role is [scoped to its kind](#project-roles) (409; clearing stays allowed), and deleting it (409) unless it is an [affiliation](#affiliations). `GroupDetailOut.dedicated_to` names the owner, and the group admin page shows a banner in place of the role selectors. A grant or role that reaches a dedicated group through any other path is the owning feature's check to report.

## Security mechanisms

### Login rate limiting

Failed login attempts are counted per username in the Django cache (Redis in production, LocMemCache in development).

| Constant | Value | Where |
|---|---|---|
| `_LOGIN_MAX_ATTEMPTS` | `10` | [api/v1/ninja.py](api/v1/ninja.py) |
| `_LOGIN_LOCKOUT_WINDOW` | `5 * 60` (5 min) | [api/v1/ninja.py](api/v1/ninja.py) |

After 10 consecutive failures the account is locked out for 5 minutes; subsequent login attempts (even with the correct password) return **429**. The counter resets on a successful login.

Cache keys:

- `login_attempts:<sha256(username.lower())>` — attempt counter, expires with the lockout window.
- `login_lockout:<sha256(username.lower())>` — set when the threshold is hit; presence of this key is what triggers the 429.

Keys are kept separate so the lockout can expire on its own schedule without interference from a stale counter, and so neither key contains a raw username.

**The failure budget is shared.** [lockout.py](lockout.py) holds every counter and charges each failure to every counter guarding the same credential: a wrong password at login also counts toward the account's step-up lockout, a wrong code at the login code prompt too, and a step-up failure toward the login counter (password) or the code prompt's (second factor). Otherwise a session holder could alternate surfaces for fifteen password guesses where one surface allows ten. The password re-checks on the two-factor management endpoints and change-password draw on the step-up budget too, and answer 429 while it is spent. A success clears only the counters of what it proved — a correct password never resets a count that may hold guessed codes. Counters are incremented with `cache.add` then `cache.incr`, so concurrent failures cannot overwrite each other's count.

### Two-factor authentication (TOTP)

Opt-in per account, from the profile page. RFC 6238 TOTP over `pyotp`, with hashed single-use recovery codes. Mechanism in [two_factor.py](two_factor.py), enrolment endpoints in [api/v1/two_factor.py](api/v1/two_factor.py), the login gate in [api/v1/ninja.py](api/v1/ninja.py).

**It applies to password login only, and that is a policy rather than an omission.** `django.contrib.auth.login` is called from three places and they authenticate differently:

| Path | Authenticates by | Policy |
|---|---|---|
| `login_endpoint` | Username + password | Where TOTP applies. |
| `oidc_callback` | An external provider's ID token | The provider owns the second factor. An account provisioned this way may have no usable password at all, so a local factor is not something it could supply; `_confirm_password` refuses enrolment with 409 for exactly that reason. |
| A project's token login (a teaching project's session join, say) | A session token in the URL, logging the browser into a **shared project account** | Exempt by design. A different authentication method with its own controls, not a password login missing its password — enrolling the shared account would break every student join. |

**Enrolment is two steps and cannot lock an account out.** `POST /me/2fa` mints a secret and returns it; `confirmed_at` stays null. Only `POST /me/2fa/confirm`, given a code proving the authenticator holds the same secret, sets it. Nothing on the login path looks at an unconfirmed row — `active_credential` is the single reader and filters on `confirmed_at`, so an abandoned or mis-scanned enrolment leaves the account signing in exactly as before.

**A code is consumed, not just checked.** A TOTP code is valid for its whole 30-second step and the server accepts one step of drift either way, so an observed code would otherwise replay for up to 90 seconds. `last_counter` records the step that was spent and any counter at or below it is refused. The claim is a conditional `UPDATE ... WHERE last_counter < %s`, atomic in one statement, so two concurrent requests carrying the same code cannot both pass. Confirmation spends its own step too, which is why signing out and back in within 30 seconds of enrolling needs the next code rather than the one just used.

**Recovery codes are hashed with SHA-256, deliberately not with the password hasher.** They are server-generated at 60 bits from a 32-symbol alphabet, so there is no dictionary to attack and no user-chosen weakness to stretch away. The hasher would also cost more than it buys in the other direction: verification compares against every unused code, so ten Argon2 verifications per attempt would make the endpoint a CPU amplifier reachable before authentication completes. The alphabet is RFC 4648 base32, which contains `O` and `I` but not `0` and `1` — so a code misread off paper is misread unambiguously, and `_normalise_backup` folds the digits onto the letters rather than rejecting them.

**The half-finished login lives on the session.** A correct password writes `pending_two_factor` — the account id, a timestamp, and the backend that verified it — and returns without calling `login()`. `_pending_two_factor` re-validates on every read, so an account deactivated or a factor reset in the intervening seconds stops the login rather than completing one that was already half-passed. The recorded backend matters: `authenticate` sets `user.backend`, a user re-read from the database in the second half has none, and `login()` refuses a user without one whenever more than one backend is configured.

**The guess budget grows.** Ten wrong codes under `login_2fa_attempts:<pk>` set `login_2fa_lockout:<pk>` for five minutes, and each further lockout lasts twice as long as the last, up to four hours (`CODE_LOCKOUT_MAX_SECONDS`), until a day passes without one or an operator resets the factor. A right code clears the count and not the run: the holder signing in daily would otherwise start the guesser over at five minutes each day. Wrong codes are remembered for a day (`CODE_MEMORY_SECONDS`), so a slow guesser meets the threshold too. A fixed five-minute lockout allowed 2,880 guesses a day, about one chance in four within a month of guessing a code that is one in a million with three valid at a time. The login prompt, step-up and `POST /me/2fa/confirm` all draw on it. Each lockout is logged as `auth.2fa_lockout` and mailed to the holder by `send_code_lockout_email`, since whoever caused it has the password or a session. The cost is that someone with the password can keep the holder from entering codes for up to four hours; the holder can change the password in that time, and an operator's factor reset ends the lockout. The password's own lockout does not grow, because anyone can cause it.

Removing the factor and minting fresh recovery codes take [step-up](#security-mechanisms), the factor included. With the password alone, whoever held a session and the password could drop the factor and then pass every step-up without it, or mint a lasting second factor of their own. Starting an enrolment re-checks the password (`_confirm_password`); confirming one needs neither, since the code is itself the proof.

**Operator recovery** is `DELETE /api/v1/user/admin/accounts/{id}/2fa` — superuser only, audited as `user.account.2fa.reset`, and emitting `auth.2fa_reset` to the security log. Someone will lose their phone, and without this the account is reachable only through a shell on the host, which makes a routine event an incident. The account's own disable endpoint accepts a recovery code in place of the authenticator's, so the operator is needed when both are lost. Signing in without the authenticator spends a recovery code as well, so a user down to one code can sign in with it but not disable the factor.

**Two settings make a factor mandatory**, both defaulting off: `TWO_FACTOR_REQUIRED_FOR_STAFF` covers accounts with `is_staff` or `is_superuser`, and `TWO_FACTOR_REQUIRED_FOR_ALL` covers every account that authenticates by password. `FOR_ALL` dominates, so the two compose rather than conflict; `two_factor_required` in [two_factor.py](two_factor.py) resolves them.

Turning either on does not lock anybody out. The blocker they once had — that an account required to enrol cannot reach the session-authenticated endpoints above, because it has no session yet — is what `POST /login/2fa/setup` solves: it enrols from the pending-login state, and `POST /login/2fa` then completes the same login with the first code. Accounts with no usable password are exempt, since enrolment re-confirms the password and an externally-authenticated account could never satisfy that.

### Step-up confirmation

A session proves someone signed in once, not that the person at the keyboard now is the one who did. Before an action that changes the platform itself — the maintenance app's requests and rollbacks, the account-administration writes listed under [account administration](#account-administration), an email change on `PATCH /me`, and removing the second factor or replacing its recovery codes — the caller confirms with a fresh credential through `confirm_step_up` in [stepup.py](stepup.py): the password, plus a TOTP or recovery code when the account has a confirmed second factor.

Which credentials an account has decides the method, and `step_up_method` reports it ahead of time so a UI can ask for the right ones: `password`, `password+totp`, or `totp` alone for an account with no usable password (provisioned through an external provider). An account with neither answers 409, since the state of the account rather than the request is the problem; such an account cannot use the feature, and re-authenticating against the provider was rejected for now as a second login flow to maintain.

A wrong or missing credential answers 400 without saying which, is logged as `auth.stepup_failed` with the reason, and counts towards a lockout: five failures lock the account out of step-up for five minutes (429), and a success clears the count. The lockout shares its failures with the login lockouts; see [login rate limiting](#security-mechanisms). The codes are spent the same way as at login, so an observed TOTP does not replay.

### Password validation

All new passwords (from `/me/change-password`, `/reset-password/confirm` and the account-administration surface) are run through Django's `validate_password` with the validators configured in `AUTH_PASSWORD_VALIDATORS`. Default validators (set in [epicurrents/settings/common.py](../epicurrents/settings/common.py)):

- `UserAttributeSimilarityValidator`
- `MinimumLengthValidator`
- `CommonPasswordValidator`
- `NumericPasswordValidator`

Validation failures raise `HttpError(400)` with a joined error string from `exc.messages`. The list above is the only place to extend — adding a custom validator means appending it to `AUTH_PASSWORD_VALIDATORS` in the relevant settings module (a project plugin's `settings.py` can extend the list since `AUTH_PASSWORD_VALIDATORS` is one of the list-append settings — see [epicurrents/README.md](../epicurrents/README.md#settings-architecture)).

### Password reset rate limiting

Per email address, one request per 5 minutes (`_RESET_RATE_WINDOW`). The rate-limit check runs **before** the user lookup, so the 429 response cannot be used to infer whether an address is registered.

The response is always `200 {"status": "ok"}` whether the address exists or not — user enumeration is prevented at the response level too. If the address exists and is active, a reset link is dispatched via `send_password_reset_email`.

Address resolution has three properties worth keeping. The address is validated before it reaches the query, because the user model does not require an email and blank is the stored default for admin-created and OIDC-provisioned accounts — an empty string otherwise matched all of them. The lookup uses `filter`, not `get`, because nothing constrains email to be unique: two active accounts can share one address, and `get` turned that into a 500, which both breaks reset for that address permanently and hands back the enumeration signal the 200-always rule exists to withhold. Every matching account gets its own link.

The audit row carries an `email_digest`, a keyed digest of the address ([epicurrents/README.md → Keyed digests](../epicurrents/README.md#keyed-digests)), only when it targets exactly one account. `log_activity` annotates the single row the middleware created for the request rather than appending, so there is one row per request no matter how many accounts matched — and `erase_subject` walks `Activity` by `target_content_type` / `target_object_id`. An untargeted row's hash is therefore unreachable by erasure, and a row that targets one of several matching accounts cannot be reached on behalf of the others. So the not-found branch records `found: False` alone, the shared-address branch records `found: True` plus `account_count`, and only the single-match branch keeps the hash, where erasure demonstrably reaches it.

Cache key: `pwd_reset_rate:<sha256(email.lower())>`. Email addresses are never stored in cache directly.

The matching client-side cooldown duration in `LoginView.vue` is hardcoded to the same window — change both together.

### Reset token

Standard Django `default_token_generator`. Links are `{FRONTEND_URL}/reset-password#uid=<b64>&token=<tok>` (invitations append `&welcome=1`); the `uid` is a urlsafe-base64 of the user PK and the token expires after 3 days (Django default — overridable via `PASSWORD_RESET_TIMEOUT` setting if needed).

The values ride in the fragment rather than the query string because a fragment never leaves the browser: it is not sent to the server serving the page, so it stays out of access and proxy logs, and it is not repeated in the `Referer` of anything the page loads. The page reads it, removes it from the address bar, and posts both values to `/reset-password/confirm` in the body.

Confirmation refuses a deactivated account with the same 400 an invalid token gets. Deactivation is how an operator answers a compromise, and a link minted before it would otherwise give the account a fresh password for the day it is reactivated.

## External login (OpenID Connect)

Single-tenant Microsoft Entra ID login, alongside the password form. **Shipped as a non-operational scaffold**: every piece is present and tested, but the feature is off (`OIDC_ENABLED=false`) and the endpoints return 404 until an operator registers an app with Entra and supplies credentials. With no credentials it cannot function, so a default deployment behaves exactly as before.

The implementation lives in [oidc.py](oidc.py) (flow logic), [auth_backends.py](auth_backends.py) (the `OIDCBackend`), and the `/oidc/*` + `/auth-config` endpoints in [api/v1/ninja.py](api/v1/ninja.py).

### Flow

Backend-driven Authorization Code with PKCE — the backend-for-frontend pattern. The flow ends in a normal Django `login()`, so it reuses the existing session cookie and CSRF model and **no token ever reaches JavaScript**:

1. The login screen calls `/auth-config`; if a provider is configured it renders a "Sign in with Microsoft" button.
2. The button is a full-page navigation to `/oidc/entra/start`. That endpoint generates `state` + `nonce` + a PKCE verifier, stashes them in the session, and 302s to Entra.
3. The user authenticates at Entra and is returned to `/oidc/entra/callback`. The callback checks `state`, exchanges the code (with the client secret, server-to-server), validates the ID token, enforces the domain allowlist, resolves or provisions the user, and opens the session.
4. The callback redirects to the SPA. The SPA's `authStore.init()` picks up the session via `/me`.

The callback is a GET that writes (it can create a `User` + `ExternalIdentity`). That is deliberate and correct for the CSRF chokepoint: the chokepoint only acts on unsafe methods, and the OAuth `state` round-trip is the flow's anti-forgery control. User provisioning happens inside `transaction.atomic()`, and because the path is under `/api/v1/` the audit middleware records it.

### Identity validation

`validate_id_token` verifies the ID-token signature against the provider JWKS (via Authlib), then `_check_claims` enforces issuer, audience, **tenant (`tid`)**, and nonce. The tenant check is the single-directory lock — without it any Microsoft account would pass. These checks are the reason [oidc.py](oidc.py) is a load-bearing file (see AGENTS.md); the contract test is [tests/test_oidc.py](tests/test_oidc.py).

### Provisioning policy

On a first login (no matching `ExternalIdentity`):

- If `OIDC_LINK_BY_VERIFIED_EMAIL` and the token carries a verified email matching exactly one active user (case-insensitively) whose address an operator set, the identity links to that account. An address the holder set through `PATCH /me` (`email_self_asserted`) never links: nothing verifies it, and without the rule a stolen session could set a victim's address and claim the victim's first provider login. Two active accounts holding the address do not link either. A candidate that fails falls through to the next rule as if nothing had matched.
- Otherwise, if `OIDC_AUTO_CREATE_USERS`, a password-less user is created (`set_unusable_password()` — these accounts authenticate only through the provider).
- Otherwise the login is refused (`auto_create_disabled`).

Returning logins match by `(provider, issuer, subject)` and skip all of the above.

### Restricting who can register — PHI containment

Limiting accounts to vetted hospital domains is the boundary that bounds PHI spread. Three controls, weakest to strongest; only #1 is in code here.

| # | Control | Where | Status |
|---|---|---|---|
| 1 | Email-domain allowlist (`OIDC_ENTRA_ALLOWED_DOMAINS`) | This app — `email_domain_allowed` in [oidc.py](oidc.py), enforced before any account is created and fails closed | **Implemented** |
| 2 | Entra "User assignment required" + per-hospital group assignment | Identity-provider side — Entra refuses to issue a token to an unassigned user | Documented, operator-configured |
| 3 | `groups`-claim gate (membership of a "signed the confidentiality agreement" group) | Would request the `groups` claim and check it in `resolve_identity` | Documented, not implemented |

Control #1 is enforced on every login (existing links included) and rejects guest / B2B accounts. The domain is that of the `email` claim only when the token says the address is verified (`xms_edov`, or `email_verified` at other providers), and of the user principal name (`upn`, then `preferred_username`) otherwise: Entra's bare `email` is the mail attribute, which Microsoft documents as [unverified and not for authorisation](https://learn.microsoft.com/en-us/entra/identity-platform/optional-claims-reference). `xms_edov` does not narrow the address to the tenant's own domains: it is true for a domain verified by whichever tenant the account resides in, and for Microsoft-account, Google and one-time-passcode addresses, so a guest's own address has it too, and only the guest check stands between a guest and a listed domain. Microsoft gives the "not for authorisation" warning for `upn` and `preferred_username` as well, because they can change. That does not weaken a domain check repeated at every login: whatever a member's principal name changes to, it sits on a domain the tenant has verified. They identify nobody here; the account is found by `sub`.

Control #1 is a backstop, not the primary gate — a domain is a crude proxy for "vetted user". Prefer #2 (or #3) as the primary control and keep #1 as defence in depth. Implementing #3 means enabling the groups claim in the Entra app's token configuration and adding a membership check alongside the domain check.

### Settings

All read in [epicurrents/settings/common.py](../epicurrents/settings/common.py); env keys are in [.env.example](../.env.example).

| Setting | Purpose |
|---|---|
| `OIDC_ENABLED` | Master switch. Off by default. |
| `OIDC_ENTRA_TENANT_ID` | Entra directory (tenant) GUID. Builds the authority and locks the `tid` check. |
| `OIDC_ENTRA_CLIENT_ID` / `OIDC_ENTRA_CLIENT_SECRET` | From the Entra app registration. |
| `OIDC_ENTRA_ALLOWED_DOMAINS` | Comma-separated email-domain allowlist (control #1). Empty = any account in the tenant. |
| `OIDC_REDIRECT_URI` | Must match the redirect URI registered in Entra exactly. Defaults to `FRONTEND_URL` + `/api/v1/user/oidc/entra/callback`. |
| `OIDC_AUTO_CREATE_USERS` | Provision a new user on first login. |
| `OIDC_LINK_BY_VERIFIED_EMAIL` | Link a first login to an existing account by verified email. |

`AUTHENTICATION_BACKENDS` gains `user.auth_backends.OIDCBackend` after `ModelBackend`; it is inert for password logins (reachable only with an `oidc_identity` kwarg).

### Taking it into production

1. **Register the app in Entra.** Microsoft Entra ID → App registrations → New registration. Supported account types: *Accounts in this organizational directory only (single tenant)*. Add a **Web** redirect URI of `https://<host>/api/v1/user/oidc/entra/callback`.
2. **Collect credentials.** Note the Application (client) ID and Directory (tenant) ID. Under Certificates & secrets create a client secret and copy its value immediately.
3. **Configure claims and permissions.** Under API permissions keep the delegated `openid`, `profile`, `email` Microsoft Graph scopes (grant admin consent if your tenant requires it). If you use the domain allowlist, add `upn`, `acct` and `xms_edov` to `email` as optional ID-token claims under Token configuration: `acct` marks a guest, and `xms_edov` is what lets an address count where the principal names are on another domain than the mail.
4. **Fill `.env`.** Set `OIDC_ENABLED=true` and the `OIDC_ENTRA_*` values; set `OIDC_REDIRECT_URI` to the exact URI registered in step 1; set `OIDC_ENTRA_ALLOWED_DOMAINS` to the vetted hospital domains.
5. **Install Authlib.** It is in [requirements.txt](../requirements.txt); rebuild the `web` and `celery` images so the dependency is present (it is imported lazily, so a missing install surfaces as a `provider_unavailable` login failure, not a boot crash).
6. **Apply the migration.** `docker compose run --rm web python manage.py migrate user` (Postgres in the stack — never run this against the host SQLite database).
7. **Recreate the containers** so the new environment is picked up. The production overlay drops the code bind mount and reads env at container creation, so use `--force-recreate`, not `restart`.
8. **Rebuild the frontend** so the login screen renders the button.
9. **Verify.** Load `/login`, complete the Microsoft flow, confirm a session is established and an `ExternalIdentity` row is created, and check the `epicurrents.security` log shows no `auth.oidc_denied` for the test user.

### Gotchas

- **The redirect URI must match Entra exactly** — scheme, host, and path, including the absence of a trailing slash. A mismatch fails at the provider before the callback runs.
- **Dev cross-origin.** The flow assumes the SPA and API share an origin (the production stack serves both from Django). With the Vite dev server on `:5173` and Django on `:8000`, the session cookie set by the callback is not sent back to the SPA origin. Test OIDC against the built, same-origin stack, not the dev server.
- **`sub` is pseudonymous but still GDPR personal data.** It re-identifies the same person on every login, so `ExternalIdentity` rows fall under the same retention / erasure rules as `User` — it is not anonymous data.
- **Provisioned users have no usable password.** They cannot use the password form or password reset; that is intended.
- **Guest / B2B accounts are rejected by a non-empty allowlist, once the token shows them as guests.** A guest's `email`, and usually `preferred_username`, is their own address, so `is_guest` goes by `acct`, an `idp` naming another directory, and the `#EXT#` of a guest's UPN. A guest whose token carries none of the three and whose own domain is on the list passes. Add `acct` as an optional claim, and before opening the feature try one guest, who should be refused, and one member, who should get in. The member matters where the tenant's domain is federated to an on-premises identity provider: what `idp` holds for such a member could not be confirmed from Microsoft's documentation, and if it names that provider, every one of them is refused as a guest.

## Access review

`manage.py access_review` gathers what a periodic review of access takes, for an operator to read beside the list of people who should have access ([access_review.py](access_review.py)):

```bash
docker compose run --rm web python manage.py access_review                    # the last quarter, to stdout
docker compose run --rm web python manage.py access_review --days 30
docker compose run --rm web python manage.py access_review --since 2026-08-01 --format json --output review.json
```

- **Accounts.** Every account, inactive ones included: tier, activation, the day it joined and last signed in, whether it holds a usable password, a confirmed second factor and an external login, its groups, its [affiliations](#affiliations), and the [project roles](#project-roles) its groups carry. An active account that never signed in is flagged `never_signed_in`, and one whose last sign-in is before the window `dormant`.
- **Superuser and staff activity.** Per superuser and staff account, the requests and the writes the `Activity` trail holds for it over the window and the day of the last one, archived rows included.
- **Account changes.** From `ObjectChangeLog` over the window: accounts created and deleted, and every change of `is_active`, `is_staff`, `is_superuser` or [group membership](#group-membership-and-the-audit-trail), with who made it. Other edits to an account are left out.
- **Group changes.** Groups created, changed (renamed, or given or relieved of a role) and deleted over the window, from the account surface's `user.group.*` activity rows.

The command reads only and decides nothing. The flags mark accounts worth a look, and an account without one is not thereby in order: whether a person still needs the access is the reviewer's to answer. The run is recorded as a `user.access_review` activity row with the window and the counts, so the trail shows that a review was produced and when, and names nobody. The output names accounts and is personal data wherever it is written.

A change made outside the account surface and outside an audited scope, in a Django shell say, is in neither trail and so not in the change sections; the accounts section still shows the resulting state. A membership change says that the membership changed and by whom, not which groups: the trail holds a digest of the result.

## Subject access export (GDPR Art. 15)

The mirror of [account erasure](#account-erasure-gdpr-art-17): erasure answers "remove what you hold about me", this answers "show me". Both are operator-mediated, and for the same reason — establishing that a requester is the subject is not a software problem, and an endpoint handing a complete personal-data dossier to whoever holds a session is a worse answer than a person doing it on request.

```bash
docker compose run --rm web python manage.py export_user --username <name>                  # to stdout
docker compose run --rm web python manage.py export_user --username <name> --output out.txt
docker compose run --rm web python manage.py export_user --username <name> --format json     # Art. 20
```

The default output is a plain-text document with a section per kind of data, because the recipient is a person exercising a right rather than a system consuming a feed — a JSON tree asks the subject to parse it before they can judge whether it is complete. `--format json` remains for an Art. 20 portability request. Both render the same classified payload, so the two cannot describe different sets of data.

The document names what it left out, so a reader can tell a deliberate omission from a gap, and empty sections say "Nothing held" rather than disappearing — an absent heading and an empty one mean different things to someone checking. The run is audited under `user.export` with the subject's id — never their name, per the [activity metadata rule](../docs/agent-rules/cross-cutting-rules.md#activity-metadata-carries-identifiers-never-names).

### What decides the contents

[`export.py`](export.py)'s `RELATION_HANDLING` classifies **every** reverse relation pointing at the user model. That is the design: an export's failure mode is silent omission, and a model added later would otherwise join the schema without joining the export, with nothing to notice until a subject received an incomplete answer. A relation nobody classified is a `manage.py check` error, not a default.

The set depends on what is installed — the active project adds between one and eight relations of its own — so projects and plugins register theirs from `AppConfig.ready()`:

```python
from user.export import register_export_relation

register_export_relation("myproject.mymodel", "author", fields=("title", "created_at"))
register_export_relation("myproject.other", "actor", omit_reason="why these rows are not the subject's data")
```

Three rules decide what goes in, and all three are about what stays out:

- **Credentials never.** Excluded by reusing `activity.audit`'s masked-field registry rather than a second list — it already declares which fields must never reach the audit trail in the clear, and the same fields must never leave in an export. A project registering a new credential field gets it excluded here without knowing the export exists. A masked or withheld field that is not a credential, such as an author-private value or text the subject wrote that is kept out of the trail, is named in `include_masked=(...)` on the registration, which `register_export_relation` takes as well; the check reports an exported field the filter would otherwise drop.
- **Other people's data never**, even when reachable from the subject's own rows. The sharp case is `ObjectChangeLog`: the subject's edits are theirs, but the `before_state` / `changes` payloads describe the object edited, which may be someone else's recording. So the change log exports the *fact* of each change and never its payloads — Art. 15(4), drawn concretely.
- **Recording and media file contents never.** The export is about the account holder; those files are clinical data about the people recorded, a different set of data subjects entirely. Metadata rows are exported so the subject sees what they uploaded; the bytes stay behind the ordinary download endpoints.

### Gotchas

- The registry is validated at `manage.py check` ([checks.py](checks.py)), because every way of getting it wrong is quiet: an unclassified relation returns less than it should, a misspelled field raises `FieldError` while a legal deadline runs, and a registration for an uninstalled model is inert in a way that looks like "we hold none of that".
- `register_export_relation` takes the **lowercase** `app_label.model_name`, as `register_subject_pii` does.
- There is no self-service endpoint yet. When one lands it should reuse `export_user_data` rather than reimplement the classification.

## Account erasure (GDPR Art. 17)

There is deliberately no self-service deletion endpoint — erasure requests are operator-mediated on a clinical platform. The fulfilment path is the ⚠️ load-bearing [`erase_user`](management/commands/erase_user.py) management command:

```bash
docker compose run --rm web python manage.py erase_user <username>          # inventory (dry run)
docker compose run --rm web python manage.py erase_user <username> --yes    # erase
```

The command, in order:

1. **Unlinks owned recording and media files.** The `author` FK cascade removes the DB rows but never touches the filesystem; a bare `User.delete()` (admin, shell) strands PHI-bearing files on disk. A failed unlink aborts before any DB deletion; re-runs are safe.
2. **Flushes the subject's DB sessions.**
3. **Deletes the `User` row**, cascading to owned recordings, media, collections, datasets, tags, annotations, access rights, subscriptions, and identities — each cascade-deleted row audited per the usual signals under a `user.account.erase` Activity.
4. **Scrubs the audit trail** via [`activity.erasure.erase_subject`](../activity/README.md#subject-erasure-gdpr-art-17): tombstones every change-log row carrying the subject's PII while preserving hash-chain verifiability, and appends a chained `erase` record. That covers the names and descriptions the user gave their collections, datasets, folders, snapshots and tags. It does not cover the text of their annotations, which is clinical content of the recording and stays in the trail with it.

For an account that was already deleted through another path, `erase_user --user-id <pk> --yes` runs the audit-trail scrub alone, and records it in the erasure record as scrub-only so a restore's re-erasure runs it again. Neither path removes the account's key from `Activity.actor` or `ObjectChangeLog.performed_by`: the first is the access log, the second is hashed.

Erasing a user does **not** erase patient data inside recordings they uploaded — those are the recordings' own data subjects, handled by the soft-delete + purge pipeline ([recordings/README.md](../recordings/README.md#soft-delete-and-purge)). The command deletes the user's recordings outright because ownership dies with the account; trash them beforehand if the deployment needs the retention window instead.

## Email delivery

`send_password_reset_email`, `send_welcome_email` and `send_code_lockout_email` ([tasks.py](tasks.py)) are this app's outbound email paths. The first is fired from `request_password_reset` via `.delay()` so the HTTP response returns immediately regardless of the SMTP backend's latency, and delivery goes through `_deliver`, which wraps `django.core.mail.send_mail` with Celery retry semantics: up to 3 retries on SMTP failure, 60-second delay between attempts, recipients hashed before anything reaches the log stream.

The task takes a user primary key, not a rendered message. It mints the reset token and reads the address inside the worker, because Celery arguments cross a broker that persists them to an append-only file — a payload holding the reset URL would leave a token valid for three days sitting on disk next to the recipient's address, until an AOF rewrite that may be months away. Add mail flows in the same shape; there is deliberately no generic send-this-text-to-this-address task to reach for.

Outside development (`DEBUG` off), neither task sends anything while `EMAIL_BACKEND` is the console backend. They log a warning naming the task and neither the recipient nor the link, because the console backend writes both to the worker's standard output, which is a shipped and retained log. The configured-backend test is `maintenance.notify.mail_configured`, reused so the two senders agree.

Email settings come from environment variables documented in [epicurrents/README.md](../epicurrents/README.md#settings-the-core-app-consumes-directly).

## Settings consumed

None directly — the user app reads `FRONTEND_URL`, `DEFAULT_FROM_EMAIL`, and the standard Django `AUTH_PASSWORD_VALIDATORS` and email backend settings from `settings`, but doesn't own them. All are documented in [epicurrents/README.md](../epicurrents/README.md#settings-the-core-app-consumes-directly).

## Project plugin extension points

| Hook | How |
|---|---|
| Add fields to the user model | Don't subclass `User`. Add a `OneToOneField(User)` profile model in your project. Access via the reverse relation you name. |
| Add a password validator | Extend `AUTH_PASSWORD_VALIDATORS` from your project's `settings.py`. The list is one of the append-merged settings, so your additions sit after the built-in validators. |
| Give an affiliation a meaning | Register a `RoleProvider` with `group_kind="affiliation"` — see [affiliations](#affiliations). |
| Add a project-specific role | Attach the role to a group (a `OneToOneField(Group)` carrier model in your project, `GroupRole` say) and register a `RoleProvider` for it — see [project roles](#project-roles). Registering is what makes the role readable on `UserOut` (inherited through membership) and settable on groups from the account surface without core importing the project. Don't conflate with `is_staff` / `is_superuser` unless the role really maps to one of those tiers — see [epicurrents/README.md](../epicurrents/README.md#cross-app-rules-this-app-enforces). |

## Tests

```bash
pytest user/tests/
```

The `make_user` / `make_superuser` fixtures live in the root [conftest.py](../conftest.py) and use an `itertools.count` counter to generate unique usernames when none is passed. Pass `username=` explicitly when the test depends on a specific name.

## Gotchas

- **An endpoint an account must reach before accepting is registered with `register_exempt_route`.** Everything else under an API mount is refused until the account accepts, including a new endpoint nobody thought about, which is the direction the gate is meant to fail in.
- **The binding version is cached for 60 seconds.** Publishing rewrites the entry, and a reader fills a missing one with `cache.add`, so a reader that read the database just before a publish cannot put the old version back over the new one; the rewrite reaches every process through production's Redis cache; with a per-process cache, as in development, another process goes on answering with the previous version until its entry expires. A cache that cannot be reached is skipped for the database, so the gate stays closed rather than failing every request. An account's acceptance is cached in its session and re-checked whenever the binding version changes.
- **The option is `--label`, not `--version`,** which Django's management commands already take.
- **`update_session_auth_hash` on password change.** `change_password_endpoint` calls this after `set_password` so the active session survives the change. Without it the user would be logged out immediately. Mirror the call in any future endpoint that mutates the password.
- **The 429 response on `/reset-password` is per-address, not per-IP.** Two different email addresses from the same IP are independent. Different addresses produce different cache keys.
- **The `_RESET_RATE_WINDOW` has a frontend twin.** `LoginView.vue` has the same duration baked in (countdown timer + error copy). Change both or the UX diverges.
- **Reset confirmation invalidates pre-existing sessions implicitly.** `set_password` rotates the session auth hash, and `django.contrib.auth.get_user` rejects any session carrying the old hash on its next request — no explicit session flush is needed. The behaviour is pinned by `test_reset_invalidates_existing_sessions`; a custom auth backend or session machinery that drops the hash check would silently reopen the gap.
- **Role reads swallow provider errors.** `read_roles` / `read_group_roles` report a provider that raises as empty rather than propagating — the user app should never crash because a project's role table is broken or unmigrated. The trade-off is that a genuine database error silently reads as "no roles" rather than surfacing.
- **`POST /login` no longer returns a `UserOut`.** It returns `{ authenticated, two_factor_required, user }`, because a correct password is not always a session. A client that reads `response.data.username` gets `undefined` rather than an error; the mock server in [frontend/mocks.ts](../frontend/mocks.ts) returns the same envelope for that reason, even though the mock account has no second factor.
- **A code that was just used to confirm an enrolment will not work at the login prompt.** Confirmation spends its own time step. Signing out and back in within 30 seconds of enrolling needs the next code, which looks like a rejected setup and is not.
- **Login rate limit is per username, not per IP.** A distributed attacker hitting one username from many IPs is still locked out after 10 attempts. The flip side: an attacker hitting many usernames from one IP is not rate-limited at all here — IP-level rate limiting belongs at the reverse proxy (SWAG / nginx).
- **`is_active=False` users are filtered everywhere.** Login auth fails, search excludes them, password reset returns `200` but doesn't dispatch an email. Deactivating a user is the recommended path for revoking access without losing their authored content (recordings, annotations) via `CASCADE` on user delete.
