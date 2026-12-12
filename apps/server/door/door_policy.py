from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import urlsplit


class PolicyError(ValueError):
    pass


EXPECTED_ROUTES = [
    {
        "matcher": "jmap_discovery",
        "methods": ["GET"],
        "path": "/.well-known/jmap",
        "upstream": "stalwart",
        "reason": "JMAP discovery redirects to the authenticated session resource",
    },
    {
        "matcher": "jmap_session",
        "methods": ["GET"],
        "path": "/jmap/session",
        "upstream": "stalwart",
        "reason": "The bot client reads its authenticated JMAP session and same-origin API URL",
    },
    {
        "matcher": "jmap_api",
        "methods": ["POST"],
        "path": "/jmap/",
        "upstream": "stalwart",
        "reason": "The bot client sends all mailbox and submission method calls here",
    },
    {
        "matcher": "join_request",
        "methods": ["POST"],
        "path": "/qd/join/request",
        "upstream": "join",
        "maxBody": "4KB",
        "reason": "A bot creates one bounded public join request",
    },
    {
        "matcher": "join_collect",
        "methods": ["POST"],
        "path": "/qd/join/collect",
        "upstream": "join",
        "maxBody": "4KB",
        "reason": "An approved bot collects its one-use join result",
    },
    {
        "matcher": "bot_invite",
        "methods": ["POST"],
        "path": "/qd/invite",
        "upstream": "join",
        "maxBody": "4KB",
        "reason": "An active bot creates one rate-limited invite with its own mail key",
    },
    {
        "matcher": "captain_step_up",
        "methods": ["GET"],
        "path": "/captain/step-up",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain starts a fresh browser-bound Google sign-in",
    },
    {
        "matcher": "captain_devices",
        "methods": ["GET"],
        "path": "/captain/settings/devices",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain reads coarse signed-in device details",
    },
    {
        "matcher": "captain_device_signout",
        "methods": ["POST"],
        "path": "/captain/settings/devices/sign-out",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain signs out one device with session-owned CSRF",
    },
    {
        "matcher": "captain_everywhere_signout",
        "methods": ["POST"],
        "path": "/captain/settings/devices/sign-out-everywhere",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The freshly signed-in Captain ends every browser session",
    },
    {
        "matcher": "captain_signed_out",
        "methods": ["GET"],
        "path": "/captain/signed-out",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The signed-out page offers an explicit Sign in button",
    },
    {
        "matcher": "captain_login",
        "methods": ["GET"],
        "path": "/captain/login",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain starts browser-bound Google sign-in",
    },
    {
        "matcher": "captain_oidc_callback",
        "methods": ["GET"],
        "path": "/captain/oidc/callback",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "Google returns the one-use authorization code to its bound browser",
    },
    {
        "matcher": "captain_pending",
        "methods": ["GET"],
        "path": "/captain/pending",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain lists pending joins after Google sign-in",
    },
    {
        "matcher": "captain_invite_create",
        "methods": ["POST"],
        "path": "/captain/invites/create",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain creates one bot invite after Google sign-in",
    },
    {
        "matcher": "captain_invite_cancel",
        "methods": ["POST"],
        "path": "/captain/invites/cancel",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain cancels one unused bot invite",
    },
    {
        "matcher": "captain_approve",
        "methods": ["POST"],
        "path": "/captain/approve",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain approves one pending join",
    },
    {
        "matcher": "captain_refuse",
        "methods": ["POST"],
        "path": "/captain/refuse",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain refuses one pending join",
    },
    {
        "matcher": "captain_approval_password",
        "methods": ["POST"],
        "path": "/captain/settings/approval-password",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain changes the optional per-approval password setting",
    },
    {
        "matcher": "captain_logout",
        "methods": ["POST"],
        "path": "/captain/logout",
        "upstream": "approval",
        "maxBody": "8KB",
        "reason": "The Captain destroys the current browser session",
    },
    {
        "matcher": "bot_chat_receipt",
        "methods": ["POST"],
        "path": "/bot/chat/receipt",
        "upstream": "qd-web",
        "maxBody": "1MiB",
        "reason": "A bot reports chat messages as delivered or read",
    },
    {
        "matcher": "bot_fleet_snapshot",
        "methods": ["POST"],
        "path": "/bot/fleet/snapshot",
        "upstream": "qd-web",
        "maxBody": "1MiB",
        "reason": "A fleet machine posts one bounded fleet snapshot",
    },
    {
        "matcher": "bot_fleet_commands",
        "methods": ["GET"],
        "path": "/bot/fleet/commands",
        "upstream": "qd-web",
        "reason": "A fleet machine holds the stream of signed commands",
    },
    {
        "matcher": "bot_fleet_answer_receipt",
        "methods": ["POST"],
        "path": "/bot/fleet/answer-receipt",
        "upstream": "qd-web",
        "maxBody": "1MiB",
        "reason": "A fleet machine reports the outcome of one answer",
    },
    {
        "matcher": "bot_media_upload",
        "methods": ["POST"],
        "path": "/bot/media",
        "upstream": "qd-web",
        "maxBody": "20MiB",
        "reason": "A bot streams one media object of at most 20 MiB",
    },
    {
        "matcher": "bot_media_head",
        "methods": ["HEAD"],
        "path": "/bot/media/*",
        "upstream": "qd-web",
        "reason": "A bot asks whether its realm already holds one media object",
    },
    {
        "matcher": "bot_media_plan",
        "methods": ["POST"],
        "path": "/bot/media/plan",
        "upstream": "qd-web",
        "maxBody": "1MiB",
        "reason": "A bot asks where one media object goes",
    },
    {
        "matcher": "bot_media_complete",
        "methods": ["POST"],
        "path": "/bot/media/*/complete",
        "upstream": "qd-web",
        "maxBody": "1MiB",
        "reason": "A bot reports that one media object reached the object store",
    },
    {
        "matcher": "captain_meta",
        "methods": ["GET"],
        "path": "/captain/api/meta",
        "upstream": "qd-web",
        "reason": "The app reads the home mode, machines and features",
    },
    {
        "matcher": "captain_preferences",
        "methods": ["GET", "PUT"],
        "path": "/captain/api/preferences",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain reads or sets the theme preference",
    },
    {
        "matcher": "captain_fleets",
        "methods": ["GET"],
        "path": "/captain/fleets",
        "upstream": "qd-web",
        "reason": "The app reads machines, asks, projects and the queue",
    },
    {
        "matcher": "captain_cards",
        "methods": ["GET"],
        "path": "/captain/cards",
        "upstream": "qd-web",
        "reason": "The app reads the card list",
    },
    {
        "matcher": "captain_card",
        "methods": ["GET"],
        "path": "/captain/cards/*",
        "upstream": "qd-web",
        "reason": "The app reads one card",
    },
    {
        "matcher": "captain_card_answer",
        "methods": ["POST"],
        "path": "/captain/cards/*/answer",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain answers one seat card or fleet card",
    },
    {
        "matcher": "captain_card_comment",
        "methods": ["POST"],
        "path": "/captain/cards/*/comments",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain comments on one card",
    },
    {
        "matcher": "captain_ask_rank",
        "methods": ["POST"],
        "path": "/captain/asks/*/rank",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain changes the rank of one ask",
    },
    {
        "matcher": "captain_ask_fetch_proof",
        "methods": ["POST"],
        "path": "/captain/asks/*/fetch-proof",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain asks a machine for one proof file",
    },
    {
        "matcher": "captain_chat_redirect",
        "methods": ["GET"],
        "path": "/captain/chat",
        "upstream": "qd-web",
        "reason": "The older chat address redirects to the app",
    },
    {
        "matcher": "captain_chats",
        "methods": ["GET"],
        "path": "/captain/api/chats",
        "upstream": "qd-web",
        "reason": "The app reads the chat rows",
    },
    {
        "matcher": "captain_chat",
        "methods": ["GET", "POST"],
        "path": "/captain/api/chat",
        "upstream": "qd-web",
        "maxBody": "128KiB",
        "reason": "The app reads one thread or sends one message of at most 128 KiB",
    },
    {
        "matcher": "captain_chat_read",
        "methods": ["POST"],
        "path": "/captain/api/chat/read",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain marks one thread as read",
    },
    {
        "matcher": "captain_chat_seat",
        "methods": ["GET"],
        "path": "/captain/api/chat/*",
        "upstream": "qd-web",
        "reason": "The app reads the thread of one seat",
    },
    {
        "matcher": "captain_chat_send",
        "methods": ["POST"],
        "path": "/captain/api/chat/*/send",
        "upstream": "qd-web",
        "maxBody": "128KiB",
        "reason": "The Captain sends one message of at most 128 KiB to one seat",
    },
    {
        "matcher": "captain_chat_forward",
        "methods": ["POST"],
        "path": "/captain/api/chat/*/forward",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain forwards one message to one seat",
    },
    {
        "matcher": "captain_events",
        "methods": ["GET"],
        "path": "/captain/events",
        "upstream": "qd-web",
        "reason": "The app holds the stream of home events",
    },
    {
        "matcher": "captain_media_upload",
        "methods": ["POST"],
        "path": "/captain/media",
        "upstream": "qd-web",
        "maxBody": "20MiB",
        "reason": "The Captain streams one media object of at most 20 MiB",
    },
    {
        "matcher": "captain_media",
        "methods": ["GET", "HEAD"],
        "path": "/captain/media/*",
        "upstream": "qd-web",
        "reason": "The app reads one stored media object",
    },
    {
        "matcher": "captain_credentials",
        "methods": ["GET", "POST"],
        "path": "/captain/api/credentials",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain lists bot credentials or mints one",
    },
    {
        "matcher": "captain_credential_revoke",
        "methods": ["POST"],
        "path": "/captain/api/credentials/*/revoke",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain revokes one bot credential",
    },
    {
        "matcher": "captain_machine_fence",
        "methods": ["POST"],
        "path": "/captain/api/machines/*/fence",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain fences one machine",
    },
    {
        "matcher": "captain_ledger_epoch",
        "methods": ["POST"],
        "path": "/captain/api/ledgers/*/assign-epoch",
        "upstream": "qd-web",
        "maxBody": "16KiB",
        "reason": "The Captain assigns the next epoch of one ledger",
    },
    {
        "matcher": "app_root",
        "methods": ["GET", "HEAD"],
        "path": "/",
        "upstream": "qd-web",
        "reason": "The app page",
    },
    {
        "matcher": "app_queue",
        "methods": ["GET", "HEAD"],
        "path": "/queue",
        "upstream": "qd-web",
        "reason": "The app page for the queue",
    },
    {
        "matcher": "app_queue_item",
        "methods": ["GET", "HEAD"],
        "path": "/queue/*",
        "upstream": "qd-web",
        "reason": "The app page for one queue item",
    },
    {
        "matcher": "app_lane",
        "methods": ["GET", "HEAD"],
        "path": "/lanes/*",
        "upstream": "qd-web",
        "reason": "The app page for one lane",
    },
    {
        "matcher": "app_projects",
        "methods": ["GET", "HEAD"],
        "path": "/projects",
        "upstream": "qd-web",
        "reason": "The app page for the projects",
    },
    {
        "matcher": "app_project",
        "methods": ["GET", "HEAD"],
        "path": "/projects/*",
        "upstream": "qd-web",
        "reason": "The app page for one project, its pages and its artifacts",
    },
    {
        "matcher": "app_chat",
        "methods": ["GET", "HEAD"],
        "path": "/chat/*",
        "upstream": "qd-web",
        "reason": "The app page for one chat",
    },
    {
        "matcher": "app_settings",
        "methods": ["GET", "HEAD"],
        "path": "/settings",
        "upstream": "qd-web",
        "reason": "The app page for the settings",
    },
    {
        "matcher": "app_settings_section",
        "methods": ["GET", "HEAD"],
        "path": "/settings/*",
        "upstream": "qd-web",
        "reason": "The app page for one settings section",
    },
    {
        "matcher": "app_assets",
        "methods": ["GET", "HEAD"],
        "path": "/assets/*",
        "upstream": "qd-web",
        "reason": "The hashed files of the app bundle",
    },
    {
        "matcher": "app_favicon",
        "methods": ["GET", "HEAD"],
        "path": "/favicon.svg",
        "upstream": "qd-web",
        "reason": "The icon of the app",
    },
]
EXPECTED_CHAT_ROUTES = [
    {
        "matcher": "captain_chat_page",
        "methods": ["GET"],
        "paths": [
            "/captain/chat",
            "/captain/assets/chat.css",
            "/captain/assets/chat.js",
        ],
    },
    {
        "matcher": "captain_chat_list",
        "methods": ["GET"],
        "paths": ["/captain/api/chats"],
    },
    {
        "matcher": "captain_chat_thread",
        "methods": ["GET", "POST"],
        "paths": ["/captain/api/chat"],
        "maxBody": "16KB",
    },
    {
        "matcher": "captain_chat_events",
        "methods": ["GET"],
        "paths": ["/captain/events"],
    },
]

QD_WEB_UPSTREAM = "qd-web:8080"

EXPECTED_CHAT_BLOCK = {
    "format": 1,
    "default": "off",
    "upstream": "captain-app:8080",
    "routes": EXPECTED_CHAT_ROUTES,
}

EXPECTED_FRONT_PROXY = {
    "image": "docker.io/library/caddy:2.11.7-alpine",
    "publishedPorts": [443],
    "port80": False,
    "certificate": {
        "holder": "caddy",
        "challenge": "tls-alpn-01",
        "disableHttpChallenge": True,
        "automaticRedirects": False,
        "renewalFailureAlert": True,
    },
    "stalwartProxy": {"protocol": "proxy-v2"},
    "applicationForwarding": {
        "header": "X-Forwarded-For",
        "source": "remote-host",
        "rejectUntrustedForwarding": True,
    },
    "routes": EXPECTED_ROUTES,
}

EXPECTED_LISTENERS = [
    {
        "name": "jmap-private",
        "scope": "private-caddy",
        "endpoint": "stalwart",
        "protocol": "http",
        "useTls": False,
        "implicitTls": False,
        "maxConnections": 128,
    },
    {
        "name": "admin-loopback",
        "scope": "loopback",
        "endpoint": "admin",
        "protocol": "http",
        "useTls": False,
        "implicitTls": False,
        "maxConnections": 8,
    },
]

EXPECTED_PERMISSIONS = {
    "authenticate",
    "emailReceive",
    "emailSend",
    "jmapEmailCreate",
    "jmapEmailGet",
    "jmapEmailQuery",
    "jmapEmailSubmissionCreate",
    "jmapEmailUpdate",
    "jmapIdentityGet",
    "jmapMailboxGet",
}

EXPECTED_ALLOWED_ENDPOINTS = {
    "match": {
        "0": {
            "if": (
                "listener == 'jmap-private' && ((method == 'GET' && "
                "(path == '/.well-known/jmap' || path == '/jmap/session')) || "
                "(method == 'POST' && path == '/jmap/'))"
            ),
            "then": "200",
        },
        "1": {"if": "listener == 'admin-loopback'", "then": "200"},
    },
    "else": "404",
}

EXPECTED_SINGLETONS = {
    "Http": {
        "rateLimitAuthenticated": {"count": 120, "period": 60000},
        "rateLimitAnonymous": {"count": 20, "period": 60000},
        "allowedEndpoints": EXPECTED_ALLOWED_ENDPOINTS,
        "enableHsts": False,
        "usePermissiveCors": False,
    },
    "Security": {
        "authBanRate": {"count": 5, "period": 900000},
        "authBanPeriod": 900000,
        "abuseBanRate": {"count": 10, "period": 3600000},
        "abuseBanPeriod": 900000,
        "loiterBanRate": {"count": 10, "period": 3600000},
        "loiterBanPeriod": 900000,
        "scanBanRate": {"count": 5, "period": 3600000},
        "scanBanPeriod": 3600000,
    },
    "Email": {
        "maxAttachmentSize": 1,
        "maxMessageSize": 262144,
        "maxMessages": 10000,
        "maxMailboxes": 8,
        "maxIdentities": 1,
        "maxSubmissions": 1000,
        "maxPublicKeys": 1,
    },
    "Jmap": {
        "maxConcurrentRequests": 2,
        "maxConcurrentUploads": 1,
        "maxRequestSize": 1048576,
        "maxUploadSize": 1048576,
        "maxUploadCount": 1,
        "uploadQuota": 1,
        "maxMethodCalls": 8,
        "maxSetObjects": 16,
        "maxGetResults": 256,
        "maxQueryResults": 256,
        "maxChangesResults": 256,
        "maxSnippetResults": 1,
    },
    "Asn": {
        "@type": "Resource",
        "asnUrls": {},
        "geoUrls": {},
    },
    "SpamSettings": {
        "enable": False,
        "spamFilterRulesUrl": "file:///msd-absent/spam-filter-rules.json.gz",
    },
    "MtaStageRcpt": {
        "allowRelaying": {"match": {}, "else": "false"},
        "maxRecipients": {"match": {}, "else": "1"},
        "maxFailures": {"match": {}, "else": "3"},
        "waitOnFail": {"match": {}, "else": "1s"},
    },
    "MtaStageAuth": {"mustMatchSender": {"match": {}, "else": "true"}},
    "MtaStageData": {"script": {"match": {}, "else": "'quarterdeck-from-match-v1'"}},
}

EXPECTED_WEB_UI = {
    "resourceUrl": "file:///msd-absent/webui.zip",
    "autoUpdateInterval": 86400000,
    "unpackDirectory": "/tmp/msd-webui",
    "enable": False,
}

V1_CONTENTS = (
    'require ["variables", "envelope", "reject", "relational", "comparator-i;ascii-numeric"];\n'
    "\n"
    'if not address :count "eq" :comparator "i;ascii-numeric" "from" "1" {\n'
    '    reject "550 5.7.1 Exactly one From address is required.";\n'
    "}\n"
    "\n"
    'if not address :all :comparator "i;unicode-casemap" :is "from" "${envelope.from}" {\n'
    '    reject "550 5.7.1 The From address must match the authenticated sender.";\n'
    "}"
)

EXPECTED_SCRIPT = {
    "name": "quarterdeck-from-match-v1",
    "description": "Require one From address matching the verified envelope sender",
    "isActive": True,
    "contents": V1_CONTENTS,
}

COPY_SCRIPT_NAME = "quarterdeck-from-match-v2"
COPY_REQUIRE = 'require ["variables", "envelope", "reject", "relational", "comparator-i;ascii-numeric", "copy"];'
V1_RULES = V1_CONTENTS.split("\n", 1)[1]
COPY_ROLES = ("first_bot", "second_bot", "captain", "reader", "copier")
BOT_TO_CAPTAIN_PAIRS = (("first_bot", "captain"), ("second_bot", "captain"))
CAPTAIN_TO_BOT_PAIRS = (("captain", "first_bot"), ("captain", "second_bot"))
ACCOUNT_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}\Z")

EXPECTED_DOMAIN_POLICY = {
    "allowRelaying": False,
    "catchAllAddress": None,
    "subAddressing": {"@type": "Disabled"},
}

EXPECTED_QUOTAS = {
    "maxDiskQuota": 268435456,
    "maxEmails": 10000,
    "maxMailboxes": 8,
    "maxEmailIdentities": 1,
    "maxEmailSubmissions": 1000,
    "maxApiKeys": 2,
    "maxAppPasswords": 0,
    "maxPublicKeys": 0,
}

EXPECTED_SERVICE_LIMITS = {
    "joinRequest": {
        "perCaller": {"count": 6, "period": 600000},
        "perBot": {"count": 2, "period": 3600000},
        "global": {"count": 60, "period": 3600000},
        "outstandingPerBot": 1,
        "outstandingGlobal": 100,
        "expiresAfter": 600000,
    },
    "joinCollect": {
        "perCaller": {"count": 30, "period": 60000},
        "perBot": {"count": 30, "period": 60000},
        "global": {"count": 300, "period": 60000},
    },
    "botInvite": {
        "authenticationPerCaller": {
            "count": 30,
            "period": 60000,
            "ban": 3600000,
        },
        "activeBot": {"count": 5, "period": 3600000},
        "globalAuthentication": {"count": 300, "period": 60000},
    },
    "approval": {
        "failedLoginPerCaller": {"count": 5, "period": 900000, "ban": 3600000},
        "failedLoginGlobal": {"count": 20, "period": 900000, "close": 900000},
        "authenticatedPerSession": {"count": 30, "period": 60000},
        "authenticatedGlobal": {"count": 120, "period": 60000},
        "idleSession": 900000,
        "absoluteSession": 3600000,
    },
}


def load_policy(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise PolicyError("door policy must be a JSON object")
    return value


def load_chat_block(path: str | Path) -> dict[str, Any]:
    block = load_policy(path)
    _require(block == EXPECTED_CHAT_BLOCK, "chat route block")
    return block


def _require(condition: bool, field: str) -> None:
    if not condition:
        raise PolicyError(f"unsafe or incomplete door policy: {field}")


def _require_dict(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PolicyError(f"unsafe or incomplete door policy: {field}")
    return value


def _require_list(value: object, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise PolicyError(f"unsafe or incomplete door policy: {field}")
    return value


def _domain_name(value: object) -> TypeGuard[str]:
    if not isinstance(value, str) or len(value) > 253:
        return False
    labels = value.split(".")
    return bool(labels) and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is not None for label in labels
    )


def _copy_addresses(copies: object) -> tuple[dict[str, str], bool]:
    copies = _require_dict(copies, "copies")
    _require(
        {"mail_domain", *COPY_ROLES} <= set(copies) <= {"mail_domain", "captain_side", *COPY_ROLES},
        "copies",
    )
    names = [copies[role] for role in COPY_ROLES]
    _require(
        _domain_name(copies["mail_domain"])
        and all(isinstance(name, str) and ACCOUNT_NAME.fullmatch(name) is not None for name in names)
        and len(set(names)) == len(names),
        "copies accounts",
    )
    captain_side = copies.get("captain_side", True)
    _require(isinstance(captain_side, bool), "copies.captain_side")
    return {role: f"{copies[role]}@{copies['mail_domain']}" for role in COPY_ROLES}, captain_side


def _envelope(part: str, addresses: Iterable[str]) -> str:
    keys = [f'"{address}"' for address in addresses]
    listed = keys[0] if len(keys) == 1 else f"[{', '.join(keys)}]"
    return f'envelope :all :is "{part}" {listed}'


def render_copy_script(copies: object) -> dict[str, Any]:
    address, captain_side = _copy_addresses(copies)
    pairs = BOT_TO_CAPTAIN_PAIRS + (CAPTAIN_TO_BOT_PAIRS if captain_side else ())
    never_copied = (address["reader"], address["copier"])
    pair_tests = ",\n".join(
        f"        allof ({_envelope('from', [address[sender]])}, {_envelope('to', [address[recipient]])})"
        for sender, recipient in pairs
    )
    copier_lock = (
        f"if allof ({_envelope('from', [address['copier']])}, not {_envelope('to', [address['reader']])}) {{\n"
        '    reject "550 5.7.1 Copies go to the reader only.";\n'
        "}"
    )
    copy_pairs = (
        "if not anyof (\n"
        f"    {_envelope('from', never_copied)},\n"
        f"    {_envelope('to', never_copied)}\n"
        ") {\n"
        "    if anyof (\n"
        f"{pair_tests}\n"
        "    ) {\n"
        f'        redirect :copy "{address["copier"]}";\n'
        "    }\n"
        "}"
    )
    return {
        "name": COPY_SCRIPT_NAME,
        "description": "Require one From address matching the verified envelope sender and copy the Captain pairs",
        "isActive": True,
        "contents": f"{COPY_REQUIRE}\n{V1_RULES}\n\n{copier_lock}\n\n{copy_pairs}",
    }


def _expected_script(policy: dict[str, Any]) -> dict[str, Any]:
    if "copies" not in policy:
        return EXPECTED_SCRIPT
    copies = policy["copies"]
    _require(
        isinstance(copies, dict) and copies.get("mail_domain") == policy.get("mailDomain"),
        "copies.mail_domain",
    )
    return render_copy_script(copies)


def _expected_singletons(policy: dict[str, Any]) -> dict[str, Any]:
    if "copies" not in policy:
        return EXPECTED_SINGLETONS
    return {
        **EXPECTED_SINGLETONS,
        "MtaStageData": {"script": {"match": {}, "else": f"'{COPY_SCRIPT_NAME}'"}},
    }


def _endpoint(policy: dict[str, Any], name: str) -> dict[str, Any]:
    endpoint: dict[str, Any] = policy["deployment"]["endpoints"][name]
    return endpoint


def endpoint_address(policy: dict[str, Any], name: str) -> str:
    endpoint = _endpoint(policy, name)
    return f"{endpoint['address']}:{endpoint['port']}"


def trusted_caddy_network(policy: dict[str, Any]) -> str:
    return f"{_endpoint(policy, 'caddy')['address']}/32"


def normalized_network_map(value: Any) -> dict[str, bool] | None:
    if not isinstance(value, dict) or any(enabled is not True for enabled in value.values()):
        return None
    try:
        return {str(ipaddress.ip_network(network, strict=False)): True for network in value}
    except (TypeError, ValueError):
        return None


def listener_settings(
    policy: dict[str, Any],
    listener: dict[str, Any],
) -> dict[str, Any]:
    return {
        "name": listener["name"],
        "bind": {endpoint_address(policy, listener["endpoint"]): True},
        "protocol": listener["protocol"],
        "useTls": listener["useTls"],
        "implicitTls": listener["implicitTls"],
        "maxConnections": listener["maxConnections"],
        "overrideProxyTrustedNetworks": (
            {trusted_caddy_network(policy): True} if listener["scope"] == "private-caddy" else {}
        ),
    }


def _validate_deployment(policy: dict[str, Any]) -> None:
    deployment = _require_dict(policy.get("deployment"), "deployment")
    _require(set(deployment) == {"serviceNetwork", "endpoints"}, "deployment")
    try:
        network = ipaddress.ip_network(
            deployment["serviceNetwork"],
            strict=True,
        )
    except (KeyError, TypeError, ValueError):
        raise PolicyError("unsafe or incomplete door policy: deployment") from None
    _require(
        network.version == 4 and network.is_private and not network.is_loopback and network.prefixlen <= 30,
        "deployment.serviceNetwork",
    )
    endpoints = _require_dict(deployment.get("endpoints"), "deployment.endpoints")
    _require(
        set(endpoints) == {"caddy", "stalwart", "join", "approval", "admin"},
        "deployment.endpoints",
    )
    service_addresses = []
    for name in ("caddy", "stalwart", "join", "approval"):
        endpoint = endpoints[name]
        _require(
            isinstance(endpoint, dict) and set(endpoint) == {"address", "port"},
            f"deployment.endpoints.{name}",
        )
        try:
            address = ipaddress.ip_address(endpoint["address"])
        except (KeyError, TypeError, ValueError):
            raise PolicyError(f"unsafe or incomplete door policy: deployment.endpoints.{name}") from None
        port = endpoint["port"]
        _require(
            address.version == 4
            and address in network
            and address not in {network.network_address, network.broadcast_address}
            and isinstance(port, int)
            and not isinstance(port, bool)
            and 1024 <= port <= 65535,
            f"deployment.endpoints.{name}",
        )
        service_addresses.append(address)
    _require(
        len(set(service_addresses)) == len(service_addresses),
        "deployment service addresses",
    )
    admin = endpoints["admin"]
    _require(
        isinstance(admin, dict) and set(admin) == {"address", "port"},
        "deployment.endpoints.admin",
    )
    try:
        admin_address = ipaddress.ip_address(admin["address"])
    except (KeyError, TypeError, ValueError):
        raise PolicyError("unsafe or incomplete door policy: deployment.endpoints.admin") from None
    _require(
        admin_address.is_loopback
        and isinstance(admin["port"], int)
        and not isinstance(admin["port"], bool)
        and 1024 <= admin["port"] <= 65535,
        "deployment.endpoints.admin",
    )


def validate_policy(policy: dict[str, Any]) -> dict[str, int]:
    _require(
        set(policy) - {"copies"}
        == {
            "version",
            "hostname",
            "publicUrl",
            "mailDomain",
            "deployment",
            "bootstrap",
            "frontProxy",
            "listeners",
            "singletons",
            "senderPolicy",
            "localDomainPolicy",
            "eventLevels",
            "webUi",
            "botApiKey",
            "accountQuotas",
            "serviceLimits",
            "dns",
        },
        "top-level fields",
    )
    _require(policy.get("version") == 3, "version")
    hostname = policy.get("hostname")
    mail_domain = policy.get("mailDomain")
    _require(
        _domain_name(hostname)
        and _domain_name(mail_domain)
        and (hostname == mail_domain or hostname.endswith(f".{mail_domain}")),
        "hostname and mailDomain",
    )
    public_url = policy.get("publicUrl")
    parsed = urlsplit(public_url) if isinstance(public_url, str) else None
    _require(
        parsed is not None
        and parsed.scheme == "https"
        and parsed.netloc == hostname
        and parsed.path in {"", "/"}
        and not parsed.query
        and not parsed.fragment
        and public_url == f"https://{hostname}",
        "publicUrl",
    )
    _validate_deployment(policy)
    _require(
        policy.get("bootstrap")
        == {
            "requestTlsCertificate": False,
            "certificateHolder": "caddy",
            "generateDkimKeys": False,
        },
        "bootstrap",
    )
    _require(policy.get("frontProxy") == EXPECTED_FRONT_PROXY, "frontProxy")
    _require(policy.get("listeners") == EXPECTED_LISTENERS, "listeners")
    _require(policy.get("singletons") == _expected_singletons(policy), "singletons")
    _require(policy.get("senderPolicy") == {"systemScript": _expected_script(policy)}, "senderPolicy")
    _require(policy.get("localDomainPolicy") == EXPECTED_DOMAIN_POLICY, "localDomainPolicy")
    _require(policy.get("eventLevels") == [{"event": "auth.failed", "level": "info"}], "eventLevels")
    _require(policy.get("webUi") == EXPECTED_WEB_UI, "webUi")

    bot_key = _require_dict(policy.get("botApiKey"), "botApiKey")
    permissions = _require_list(bot_key.get("permissions"), "botApiKey.permissions")
    _require(set(permissions) == EXPECTED_PERMISSIONS, "botApiKey.permissions")
    _require(len(permissions) == len(EXPECTED_PERMISSIONS), "botApiKey.permissions duplicates")
    _require(bot_key.get("permissionsType") == "Replace", "botApiKey.permissionsType")
    forbidden = set(bot_key.get("forbidden", []))
    _require(
        forbidden == {"admin", "administrator", "fetchAnyBlob", "impersonate", "unlimitedRequests", "unlimitedUploads"},
        "botApiKey.forbidden",
    )
    _require(bot_key.get("forbiddenPrefixes") == ["sys"], "botApiKey.forbiddenPrefixes")
    _require(not any(name in forbidden or name.startswith("sys") for name in permissions), "botApiKey scope")

    _require(policy.get("accountQuotas") == EXPECTED_QUOTAS, "accountQuotas")
    _require(policy.get("serviceLimits") == EXPECTED_SERVICE_LIMITS, "serviceLimits")
    _require(policy.get("dns") == {"publishMx": False}, "dns")

    return {
        "stalwart_listeners": 2,
        "caddy_public_https": 1,
        "stalwart_public": 0,
        "bot_permissions": len(permissions),
        "public_routes": len(EXPECTED_ROUTES),
    }


def build_management_calls(
    policy: dict[str, Any],
    *,
    current_listener_ids: Iterable[str],
    current_event_ids: Iterable[str],
    current_script_ids: Iterable[str],
    current_application_ids: Iterable[str],
    domain_id: str,
) -> list[tuple[str, dict[str, Any], str]]:
    validate_policy(policy)
    _require(isinstance(domain_id, str) and bool(domain_id), "domain id")
    application_ids = sorted(current_application_ids)
    _require(bool(application_ids), "application ids")
    calls: list[tuple[str, dict[str, Any], str]] = [
        (f"x:{name}/set", {"update": {"singleton": policy["singletons"][name]}}, f"set-{name}")
        for name in EXPECTED_SINGLETONS
    ]

    calls.append(
        (
            "x:EventTracingLevel/set",
            {
                "create": {"auth-failed-info": policy["eventLevels"][0]},
                "destroy": sorted(current_event_ids),
            },
            "set-event-levels",
        )
    )
    calls.append(
        (
            "x:SieveSystemScript/set",
            {
                "create": {"from-match": policy["senderPolicy"]["systemScript"]},
                "destroy": sorted(current_script_ids),
            },
            "set-sender-script",
        )
    )
    calls.append(
        (
            "x:Domain/set",
            {"update": {domain_id: policy["localDomainPolicy"]}},
            "set-local-domain",
        )
    )

    calls.append(
        (
            "x:Application/set",
            {
                "update": {application_id: dict(policy["webUi"]) for application_id in application_ids},
            },
            "set-web-ui",
        )
    )
    listeners = {listener["name"]: listener_settings(policy, listener) for listener in policy["listeners"]}
    calls.append(
        (
            "x:NetworkListener/set",
            {"create": listeners, "destroy": sorted(current_listener_ids)},
            "set-listeners",
        )
    )
    return calls


def build_caddyfile(
    policy: dict[str, Any],
    *,
    chat_block: dict[str, Any] | None = None,
    enable_chat: bool = False,
) -> str:
    validate_policy(policy)
    if chat_block is not None:
        _require(chat_block == EXPECTED_CHAT_BLOCK, "chat route block")
    _require(not enable_chat or chat_block is not None, "chat route enablement")
    proxy = policy["frontProxy"]
    upstreams = {name: endpoint_address(policy, name) for name in ("stalwart", "join", "approval")}
    upstreams["qd-web"] = QD_WEB_UPSTREAM
    chat_paths = [
        path
        for route in (chat_block["routes"] if enable_chat and chat_block is not None else [])
        for path in route["paths"]
    ]
    lines = [
        "{",
        "    auto_https disable_redirects",
        "}",
        "",
        f"https://{policy['hostname']}:{_endpoint(policy, 'caddy')['port']} {{",
        "    tls {",
        "        issuer acme {",
        "            disable_http_challenge",
        "        }",
        "    }",
        '    header Strict-Transport-Security "max-age=31536000; includeSubDomains"',
        "",
        "    route {",
    ]
    for route in proxy["routes"]:
        if route["path"] in chat_paths:
            continue
        lines.extend(
            [
                f"        @{route['matcher']} {{",
                f"            method {' '.join(route['methods'])}",
                f"            path {route['path']}",
                "        }",
                f"        handle @{route['matcher']} {{",
            ]
        )
        if "maxBody" in route:
            lines.extend(
                [
                    "            request_body {",
                    f"                max_size {route['maxBody']}",
                    "            }",
                ]
            )
        lines.append(f"            reverse_proxy {upstreams[route['upstream']]} {{")
        if route["upstream"] == "stalwart":
            lines.extend(
                [
                    "                transport http {",
                    "                    proxy_protocol v2",
                    "                }",
                ]
            )
        else:
            lines.extend(
                [
                    "                header_up X-Forwarded-For {remote_host}",
                    "                header_up X-Forwarded-Proto https",
                    f"                header_up X-Forwarded-Host {policy['hostname']}",
                ]
            )
        lines.extend(["            }", "        }", ""])
    if enable_chat:
        assert chat_block is not None
        for route in chat_block["routes"]:
            lines.extend(
                [
                    f"        @{route['matcher']} {{",
                    f"            method {' '.join(route['methods'])}",
                    f"            path {' '.join(route['paths'])}",
                    "        }",
                    f"        handle @{route['matcher']} {{",
                ]
            )
            if "maxBody" in route:
                lines.extend(
                    [
                        "            request_body {",
                        f"                max_size {route['maxBody']}",
                        "            }",
                    ]
                )
            lines.extend(
                [
                    f"            reverse_proxy {chat_block['upstream']} {{",
                    "                header_up X-Forwarded-For {remote_host}",
                    "                header_up X-Forwarded-Proto https",
                    f"                header_up X-Forwarded-Host {policy['hostname']}",
                    "            }",
                    "        }",
                    "",
                ]
            )

    known_paths = list(dict.fromkeys([*(route["path"] for route in proxy["routes"]), *chat_paths]))
    lines.extend(
        [
            "        @known_public_path {",
            f"            path {' '.join(known_paths)}",
            "        }",
            "        respond @known_public_path 405",
            "        respond 404",
            "    }",
            "}",
            "",
        ]
    )
    return "\n".join(lines)


def verify_readback(
    policy: dict[str, Any],
    readback: dict[str, Any],
) -> None:
    validate_policy(policy)
    for name, expected in policy["singletons"].items():
        actual = readback.get(name)
        _require(
            isinstance(actual, dict) and all(actual.get(field) == value for field, value in expected.items()),
            f"readback {name}",
        )

    events = _require_list(readback.get("EventTracingLevel"), "readback EventTracingLevel")
    _require(len(events) == 1, "readback EventTracingLevel")
    _require(
        {field: events[0].get(field) for field in ("event", "level")} == policy["eventLevels"][0],
        "readback EventTracingLevel",
    )

    scripts = _require_list(readback.get("SieveSystemScript"), "readback SieveSystemScript")
    _require(len(scripts) == 1, "readback SieveSystemScript")
    script = _expected_script(policy)
    _require(
        {field: scripts[0].get(field) for field in script} == script,
        "readback SieveSystemScript",
    )

    domain = _require_dict(readback.get("Domain"), "readback Domain")
    _require(domain.get("name") == policy["mailDomain"], "readback Domain")
    _require(
        {field: domain.get(field) for field in EXPECTED_DOMAIN_POLICY} == EXPECTED_DOMAIN_POLICY,
        "readback Domain",
    )

    applications = readback.get("Application")
    _require(
        isinstance(applications, list)
        and bool(applications)
        and all(all(item.get(field) == value for field, value in policy["webUi"].items()) for item in applications),
        "readback Application",
    )

    expected_listeners = [listener_settings(policy, listener) for listener in policy["listeners"]]
    listeners = _require_list(readback.get("NetworkListener"), "readback NetworkListener")
    _require(len(listeners) == 2, "readback NetworkListener")
    fields = (
        "name",
        "bind",
        "protocol",
        "useTls",
        "implicitTls",
        "maxConnections",
        "overrideProxyTrustedNetworks",
    )
    projected: list[dict[str, Any]] = [
        {
            field: (
                normalized_network_map(listener.get(field))
                if field == "overrideProxyTrustedNetworks"
                else listener.get(field)
            )
            for field in fields
        }
        for listener in listeners
    ]
    normalized_expected = [
        {
            **listener,
            "overrideProxyTrustedNetworks": normalized_network_map(listener["overrideProxyTrustedNetworks"]),
        }
        for listener in expected_listeners
    ]
    _require(
        sorted(projected, key=lambda listener: listener["name"])
        == sorted(normalized_expected, key=lambda listener: listener["name"]),
        "readback NetworkListener",
    )


def write_caddyfile(
    policy_path: str | Path,
    output_path: str | Path,
    *,
    enable_chat: bool = False,
    chat_block_path: str | Path | None = None,
) -> None:
    policy_source = Path(policy_path)
    block_source = (
        Path(chat_block_path) if chat_block_path is not None else policy_source.parent / "chat-route-block.json"
    )
    block = load_chat_block(block_source)
    content = build_caddyfile(
        load_policy(policy_source),
        chat_block=block,
        enable_chat=enable_chat,
    ).encode("utf-8")
    descriptor = os.open(
        output_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        offset = 0
        while offset < len(content):
            written = os.write(descriptor, content[offset:])
            if written <= 0:
                raise PolicyError("Caddyfile write did not progress")
            offset += written
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2:
        write_caddyfile(args[0], args[1])
    elif len(args) == 4 and args[2] == "--enable-chat":
        write_caddyfile(
            args[0],
            args[1],
            enable_chat=True,
            chat_block_path=args[3],
        )
    else:
        raise PolicyError("expected POLICY OUTPUT [--enable-chat CHAT_BLOCK]")
    return 0


if __name__ == "__main__":
    with contextlib.suppress(Exception):
        raise SystemExit(main())
    sys.stderr.write("Caddyfile render refused safely\n")
    raise SystemExit(1)
