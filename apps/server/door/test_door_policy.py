import copy
import ipaddress
import re
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import door_policy

ROOT = Path(__file__).resolve().parent
POLICY = ROOT / "door-policy.json"
CHAT_BLOCK = ROOT / "chat-route-block.json"
QD_WEB = "qd-web:8080"
CAPTAIN_APP = "captain-app:8080"
LEDGER = "0b6f7c0e-1111-4222-8333-444455556666"
SHA256 = "a" * 64
HOSTED_ROUTES = [
    ("bot_chat_receipt", "POST", "/bot/chat/receipt", "1MiB"),
    ("bot_fleet_snapshot", "POST", "/bot/fleet/snapshot", "1MiB"),
    ("bot_fleet_commands", "GET", "/bot/fleet/commands", None),
    ("bot_fleet_answer_receipt", "POST", "/bot/fleet/answer-receipt", "1MiB"),
    ("bot_media_upload", "POST", "/bot/media", "20MiB"),
    ("bot_media_head", "HEAD", "/bot/media/*", None),
    ("bot_media_plan", "POST", "/bot/media/plan", "1MiB"),
    ("bot_media_complete", "POST", "/bot/media/*/complete", "1MiB"),
    ("captain_meta", "GET", "/captain/api/meta", None),
    ("captain_preferences", "GET PUT", "/captain/api/preferences", "16KiB"),
    ("captain_fleets", "GET", "/captain/fleets", None),
    ("captain_cards", "GET", "/captain/cards", None),
    ("captain_card", "GET", "/captain/cards/*", None),
    ("captain_card_answer", "POST", "/captain/cards/*/answer", "16KiB"),
    ("captain_card_comment", "POST", "/captain/cards/*/comments", "16KiB"),
    ("captain_ask_rank", "POST", "/captain/asks/*/rank", "16KiB"),
    ("captain_ask_fetch_proof", "POST", "/captain/asks/*/fetch-proof", "16KiB"),
    ("captain_chat_redirect", "GET", "/captain/chat", None),
    ("captain_chats", "GET", "/captain/api/chats", None),
    ("captain_chat", "GET POST", "/captain/api/chat", "128KiB"),
    ("captain_chat_read", "POST", "/captain/api/chat/read", "16KiB"),
    ("captain_chat_seat", "GET", "/captain/api/chat/*", None),
    ("captain_chat_send", "POST", "/captain/api/chat/*/send", "128KiB"),
    ("captain_chat_forward", "POST", "/captain/api/chat/*/forward", "16KiB"),
    ("captain_events", "GET", "/captain/events", None),
    ("captain_media_upload", "POST", "/captain/media", "20MiB"),
    ("captain_media", "GET HEAD", "/captain/media/*", None),
    ("captain_credentials", "GET POST", "/captain/api/credentials", "16KiB"),
    ("captain_credential_revoke", "POST", "/captain/api/credentials/*/revoke", "16KiB"),
    ("captain_machine_fence", "POST", "/captain/api/machines/*/fence", "16KiB"),
    ("captain_ledger_epoch", "POST", "/captain/api/ledgers/*/assign-epoch", "16KiB"),
    ("app_root", "GET HEAD", "/", None),
    ("app_queue", "GET HEAD", "/queue", None),
    ("app_queue_item", "GET HEAD", "/queue/*", None),
    ("app_lane", "GET HEAD", "/lanes/*", None),
    ("app_projects", "GET HEAD", "/projects", None),
    ("app_project", "GET HEAD", "/projects/*", None),
    ("app_chat", "GET HEAD", "/chat/*", None),
    ("app_settings", "GET HEAD", "/settings", None),
    ("app_settings_section", "GET HEAD", "/settings/*", None),
    ("app_assets", "GET HEAD", "/assets/*", None),
    ("app_favicon", "GET HEAD", "/favicon.svg", None),
]
HANDLE = re.compile(
    r"        @(?P<matcher>\w+) \{\n"
    r"            method (?P<methods>[A-Z ]+)\n"
    r"            path (?P<paths>[^\n]+)\n"
    r"        \}\n"
    r"        handle @(?P=matcher) \{\n"
    r"(?:            request_body \{\n                max_size (?P<limit>\w+)\n            \}\n)?"
    r"            reverse_proxy (?P<upstream>\S+) \{\n"
)
KNOWN_PATHS = re.compile(
    r"        @known_public_path \{\n            path ([^\n]+)\n        \}\n"
    r"        respond @known_public_path 405\n        respond 404\n"
)

Change = Callable[[dict[str, Any]], object]
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class Handle(NamedTuple):
    matcher: str
    methods: tuple[str, ...]
    paths: tuple[str, ...]
    limit: str | None
    upstream: str


def handles(caddyfile: str) -> list[Handle]:
    return [
        Handle(
            found["matcher"],
            tuple(found["methods"].split()),
            tuple(found["paths"].split()),
            found["limit"],
            found["upstream"],
        )
        for found in HANDLE.finditer(caddyfile)
    ]


def is_subtree(pattern: str) -> bool:
    return pattern.count("*") == 1 and pattern.endswith("*")


def caddy_path_matches(pattern: str, path: str) -> bool:
    pattern, path = pattern.lower(), path.lower()
    if is_subtree(pattern):
        return path.startswith(pattern[:-1])
    return re.fullmatch("[^/]*".join(re.escape(part) for part in pattern.split("*")), path) is not None


def owners(found: list[Handle], method: str, path: str) -> list[Handle]:
    return [
        handle
        for handle in found
        if method in handle.methods and any(caddy_path_matches(pattern, path) for pattern in handle.paths)
    ]


def door_answer(caddyfile: str, method: str, path: str) -> tuple[str, str | None] | int:
    matched = owners(handles(caddyfile), method, path)
    if matched:
        return matched[0].upstream, matched[0].limit
    known = KNOWN_PATHS.search(caddyfile)
    if known is None:
        raise AssertionError("the Caddyfile has no default refusal")
    return 405 if any(caddy_path_matches(pattern, path) for pattern in known.group(1).split()) else 404


def renders() -> dict[str, str]:
    policy = door_policy.load_policy(POLICY)
    block = door_policy.load_chat_block(CHAT_BLOCK)
    return {
        "default": door_policy.build_caddyfile(policy, chat_block=block),
        "chat enabled": door_policy.build_caddyfile(policy, chat_block=block, enable_chat=True),
    }


class DoorPolicyTests(unittest.TestCase):
    def test_front_proxy_and_private_stalwart_calls_are_exact(self) -> None:
        policy = door_policy.load_policy(POLICY)
        self.assertEqual(
            door_policy.validate_policy(policy),
            {
                "stalwart_listeners": 2,
                "caddy_public_https": 1,
                "stalwart_public": 0,
                "bot_permissions": 10,
                "public_routes": 62,
            },
        )
        self.assertEqual(
            policy["publicUrl"],
            f"https://{policy['hostname']}",
        )
        self.assertEqual(policy["frontProxy"]["publishedPorts"], [443])
        self.assertFalse(policy["frontProxy"]["port80"])
        self.assertEqual(
            policy["frontProxy"]["certificate"],
            {
                "holder": "caddy",
                "challenge": "tls-alpn-01",
                "disableHttpChallenge": True,
                "automaticRedirects": False,
                "renewalFailureAlert": True,
            },
        )

        calls = door_policy.build_management_calls(
            policy,
            current_listener_ids=["old-listener"],
            current_event_ids=["old-event"],
            current_script_ids=["old-script"],
            current_application_ids=["application-b", "application-a"],
            domain_id="domain-1",
        )
        self.assertEqual(
            [call[0] for call in calls],
            [
                "x:Http/set",
                "x:Security/set",
                "x:Email/set",
                "x:Jmap/set",
                "x:Asn/set",
                "x:SpamSettings/set",
                "x:MtaStageRcpt/set",
                "x:MtaStageAuth/set",
                "x:MtaStageData/set",
                "x:EventTracingLevel/set",
                "x:SieveSystemScript/set",
                "x:Domain/set",
                "x:Application/set",
                "x:NetworkListener/set",
            ],
        )
        listener_set = calls[-1][1]
        self.assertEqual(listener_set["destroy"], ["old-listener"])
        self.assertEqual(
            listener_set["create"],
            {
                listener["name"]: door_policy.listener_settings(
                    policy,
                    listener,
                )
                for listener in policy["listeners"]
            },
        )
        self.assertEqual(
            calls[-4][1]["create"]["from-match"],
            policy["senderPolicy"]["systemScript"],
        )
        self.assertEqual(
            calls[-3][1],
            {
                "update": {"domain-1": policy["localDomainPolicy"]},
            },
        )
        self.assertEqual(
            calls[-2],
            (
                "x:Application/set",
                {
                    "update": {
                        "application-a": policy["webUi"],
                        "application-b": policy["webUi"],
                    },
                },
                "set-web-ui",
            ),
        )
        self.assertEqual(policy["singletons"]["Email"]["maxPublicKeys"], 1)
        self.assertEqual(policy["singletons"]["Jmap"]["maxSnippetResults"], 1)
        for name in ("MtaStageRcpt", "MtaStageAuth", "MtaStageData"):
            with self.subTest(singleton=name):
                for expression in policy["singletons"][name].values():
                    self.assertEqual(expression.get("match"), {})
        self.assertFalse(policy["senderPolicy"]["systemScript"]["contents"].endswith("\n"))
        self.assertEqual(
            policy["singletons"]["Asn"],
            {"@type": "Resource", "asnUrls": {}, "geoUrls": {}},
        )
        self.assertEqual(
            policy["singletons"]["SpamSettings"],
            {
                "enable": False,
                "spamFilterRulesUrl": "file:///msd-absent/spam-filter-rules.json.gz",
            },
        )
        self.assertEqual(
            policy["webUi"],
            {
                "resourceUrl": "file:///msd-absent/webui.zip",
                "autoUpdateInterval": 86400000,
                "unpackDirectory": "/tmp/msd-webui",
                "enable": False,
            },
        )

    def test_jmap_api_route_and_endpoint_expression_are_exact(self) -> None:
        policy = door_policy.load_policy(POLICY)
        api_route = next(route for route in policy["frontProxy"]["routes"] if route["matcher"] == "jmap_api")
        self.assertEqual(api_route["methods"], ["POST"])
        self.assertEqual(api_route["path"], "/jmap/")
        self.assertNotIn(
            "/jmap",
            {route["path"] for route in policy["frontProxy"]["routes"]},
        )
        self.assertNotIn(
            "/jmap/*",
            {route["path"] for route in policy["frontProxy"]["routes"]},
        )

        allowed = policy["singletons"]["Http"]["allowedEndpoints"]
        self.assertEqual(allowed, door_policy.EXPECTED_ALLOWED_ENDPOINTS)
        expression = allowed["match"]["0"]["if"]
        self.assertIn("method == 'POST' && path == '/jmap/'", expression)
        self.assertNotIn("method == 'POST' && path == '/jmap'", expression)
        self.assertNotIn("/jmap/*", expression)

        for refused_path in ("/jmap", "/jmap/*"):
            unsafe = copy.deepcopy(policy)
            next(route for route in unsafe["frontProxy"]["routes"] if route["matcher"] == "jmap_api")["path"] = (
                refused_path
            )
            with self.subTest(refused_path=refused_path), self.assertRaises(door_policy.PolicyError):
                door_policy.validate_policy(unsafe)

    def test_jmap_post_body_limit_matches_request_limit_without_opening_uploads(self) -> None:
        policy = door_policy.load_policy(POLICY)
        jmap = policy["singletons"]["Jmap"]
        self.assertEqual(jmap["maxRequestSize"], 1048576)
        self.assertEqual(jmap["maxUploadSize"], jmap["maxRequestSize"])
        self.assertEqual(
            {
                key: jmap[key]
                for key in (
                    "maxConcurrentUploads",
                    "maxUploadCount",
                    "uploadQuota",
                )
            },
            {
                "maxConcurrentUploads": 1,
                "maxUploadCount": 1,
                "uploadQuota": 1,
            },
        )
        self.assertNotIn(
            "/jmap/upload",
            {route["path"] for route in policy["frontProxy"]["routes"]},
        )
        self.assertNotIn(
            "unlimitedUploads",
            policy["botApiKey"]["permissions"],
        )

    def test_caddyfile_is_443_only_exact_and_passes_real_client_addresses(self) -> None:
        policy = door_policy.load_policy(POLICY)
        caddyfile = door_policy.build_caddyfile(policy)
        caddy = policy["deployment"]["endpoints"]["caddy"]
        self.assertIn("auto_https disable_redirects", caddyfile)
        self.assertIn("disable_http_challenge", caddyfile)
        self.assertIn(
            f"https://{policy['hostname']}:{caddy['port']}",
            caddyfile,
        )
        self.assertNotRegex(caddyfile, r"(?m)^\s*:80\b")
        self.assertEqual(caddyfile.count("proxy_protocol v2"), 3)
        self.assertNotIn("/jmap/*", caddyfile)
        self.assertNotIn("/jmap/upload", caddyfile)
        self.assertNotIn("/jmap/download", caddyfile)
        self.assertNotIn("/jmap/eventsource", caddyfile)
        for route in policy["frontProxy"]["routes"]:
            self.assertIn(route["path"], caddyfile)
        self.assertIn("respond @known_public_path 405", caddyfile)
        self.assertTrue(caddyfile.rstrip().endswith("}"))
        self.assertIn("respond 404", caddyfile)
        for path in ("/captain/assets/chat.css", "/captain/assets/chat.js"):
            self.assertNotIn(path, caddyfile)
        self.assertNotIn("captain-app", caddyfile)

    def test_chat_route_block_is_separate_off_by_default_and_exact_when_enabled(self) -> None:
        policy = door_policy.load_policy(POLICY)
        block = door_policy.load_chat_block(CHAT_BLOCK)

        default = door_policy.build_caddyfile(
            policy,
            chat_block=block,
        )
        self.assertNotIn("captain-app", default)
        self.assertNotIn("/captain/assets/chat", default)

        enabled = door_policy.build_caddyfile(
            policy,
            chat_block=block,
            enable_chat=True,
        )
        self.assertEqual(
            enabled.count("reverse_proxy captain-app:8080"),
            4,
        )
        for route in block["routes"]:
            for path in route["paths"]:
                self.assertIn(path, enabled)
        self.assertIn("request_body", enabled)
        self.assertIn("max_size 16KB", enabled)
        self.assertNotIn("path /*", enabled)
        self.assertNotRegex(enabled, r"(?m)^\s*:80\b")

        changes: tuple[Change, ...] = (
            lambda value: value.update(default="on"),
            lambda value: value.update(upstream="captain-app:80"),
            lambda value: value["routes"][0].update(paths=["/*"]),
            lambda value: value["routes"][2].pop("maxBody"),
        )
        for change in changes:
            unsafe = copy.deepcopy(block)
            change(unsafe)
            with self.assertRaises(door_policy.PolicyError):
                door_policy.build_caddyfile(
                    policy,
                    chat_block=unsafe,
                    enable_chat=True,
                )

    def test_an_enabled_chat_block_keeps_its_paths_and_the_default_sends_them_to_qd_web(self) -> None:
        rendered = renders()
        shared = [
            ("GET", "/captain/chat", None, None),
            ("GET", "/captain/api/chats", None, None),
            ("GET", "/captain/api/chat", "128KiB", "16KB"),
            ("POST", "/captain/api/chat", "128KiB", "16KB"),
            ("GET", "/captain/events", None, None),
        ]
        for method, path, hosted_limit, legacy_limit in shared:
            with self.subTest(method=method, path=path):
                self.assertEqual(door_answer(rendered["default"], method, path), (QD_WEB, hosted_limit))
                self.assertEqual(door_answer(rendered["chat enabled"], method, path), (CAPTAIN_APP, legacy_limit))
        for path in ("/captain/assets/chat.css", "/captain/assets/chat.js"):
            with self.subTest(path=path):
                self.assertEqual(door_answer(rendered["default"], "GET", path), 404)
                self.assertEqual(door_answer(rendered["chat enabled"], "GET", path), (CAPTAIN_APP, None))
        for method, path, limit in (
            ("GET", "/captain/api/chat/bot-a", None),
            ("POST", "/captain/api/chat/bot-a/send", "128KiB"),
            ("GET", "/captain/cards", None),
            ("GET", "/", None),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(door_answer(rendered["chat enabled"], method, path), (QD_WEB, limit))

    def test_no_request_has_two_owners_so_route_order_never_decides(self) -> None:
        for name, caddyfile in renders().items():
            found = handles(caddyfile)
            patterns = [pattern for handle in found for pattern in handle.paths]
            words = sorted({word for pattern in patterns for word in pattern.split("/") if word and "*" not in word})
            self.assertEqual(len({handle.matcher for handle in found}), len(found))
            for handle in found:
                for pattern in handle.paths:
                    samples = {pattern.replace("*", word) for word in words}
                    if is_subtree(pattern):
                        samples |= {f"{pattern[:-1]}{word}/{deeper}" for word in words for deeper in words}
                    for sample in sorted(samples):
                        for method in handle.methods:
                            claimed = [owner.matcher for owner in owners(found, method, sample)]
                            if claimed != [handle.matcher]:
                                self.fail(f"{name}: {method} {sample} is claimed by {claimed}")

    def test_hosted_routes_reach_qd_web_with_exact_methods_paths_and_body_limits(self) -> None:
        policy = door_policy.load_policy(POLICY)
        routes = policy["frontProxy"]["routes"]
        self.assertEqual(
            [
                (
                    route["matcher"],
                    " ".join(route["methods"]),
                    route["path"],
                    route.get("maxBody"),
                )
                for route in routes
                if route["upstream"] == "qd-web"
            ],
            HOSTED_ROUTES,
        )
        self.assertEqual(len(HOSTED_ROUTES), 42)
        self.assertEqual(
            [route["upstream"] for route in routes[-42:]],
            ["qd-web"] * 42,
        )
        self.assertEqual(door_policy.QD_WEB_UPSTREAM, QD_WEB)
        self.assertNotIn("qd-web", policy["deployment"]["endpoints"])

        caddyfile = door_policy.build_caddyfile(policy)
        self.assertEqual(caddyfile.count("reverse_proxy qd-web:8080 {"), 42)
        for matcher, method, path, limit in HOSTED_ROUTES:
            body = (
                []
                if limit is None
                else [
                    "            request_body {",
                    f"                max_size {limit}",
                    "            }",
                ]
            )
            rendered = "\n".join(
                [
                    f"        @{matcher} {{",
                    f"            method {method}",
                    f"            path {path}",
                    "        }",
                    f"        handle @{matcher} {{",
                    *body,
                    "            reverse_proxy qd-web:8080 {",
                    "                header_up X-Forwarded-For {remote_host}",
                    "                header_up X-Forwarded-Proto https",
                    f"                header_up X-Forwarded-Host {policy['hostname']}",
                    "            }",
                    "        }",
                    "",
                ]
            )
            with self.subTest(matcher=matcher):
                self.assertEqual(caddyfile.count(rendered), 1)

    def test_every_request_the_server_serves_reaches_qd_web_with_the_server_limit(self) -> None:
        caddyfile = door_policy.build_caddyfile(door_policy.load_policy(POLICY))
        served = [
            ("POST", "/bot/chat/receipt", "1MiB"),
            ("POST", "/bot/fleet/snapshot", "1MiB"),
            ("GET", "/bot/fleet/commands", None),
            ("POST", "/bot/fleet/answer-receipt", "1MiB"),
            ("POST", "/bot/media", "20MiB"),
            ("HEAD", f"/bot/media/{SHA256}", None),
            ("POST", "/bot/media/plan", "1MiB"),
            ("POST", f"/bot/media/{SHA256}/complete", "1MiB"),
            ("GET", "/captain/api/meta", None),
            ("GET", "/captain/api/preferences", "16KiB"),
            ("PUT", "/captain/api/preferences", "16KiB"),
            ("GET", "/captain/fleets", None),
            ("GET", "/captain/cards", None),
            ("GET", "/captain/cards/bot-a-1", None),
            ("POST", "/captain/cards/bot-a-1/answer", "16KiB"),
            ("POST", f"/captain/cards/fleet:{LEDGER}:3:card-a42-3/answer", "16KiB"),
            ("POST", "/captain/cards/bot-a-1/comments", "16KiB"),
            ("POST", f"/captain/asks/{LEDGER}:3:a42/rank", "16KiB"),
            ("POST", f"/captain/asks/{LEDGER}:3:a42/fetch-proof", "16KiB"),
            ("GET", "/captain/chat", None),
            ("GET", "/captain/api/chats", None),
            ("GET", "/captain/api/chat", "128KiB"),
            ("POST", "/captain/api/chat", "128KiB"),
            ("POST", "/captain/api/chat/read", "16KiB"),
            ("GET", "/captain/api/chat/bot-a", None),
            ("POST", "/captain/api/chat/bot-a/send", "128KiB"),
            ("POST", "/captain/api/chat/bot-a/forward", "16KiB"),
            ("GET", "/captain/events", None),
            ("POST", "/captain/media", "20MiB"),
            ("GET", f"/captain/media/{SHA256}", None),
            ("HEAD", f"/captain/media/{SHA256}", None),
            ("GET", "/captain/api/credentials", "16KiB"),
            ("POST", "/captain/api/credentials", "16KiB"),
            ("POST", "/captain/api/credentials/0123456789abcdef/revoke", "16KiB"),
            ("POST", "/captain/api/machines/machine-a/fence", "16KiB"),
            ("POST", f"/captain/api/ledgers/{LEDGER}/assign-epoch", "16KiB"),
            *(
                (method, path, None)
                for method in ("GET", "HEAD")
                for path in (
                    "/",
                    "/queue",
                    "/queue/bot-a-1",
                    f"/lanes/{LEDGER}:3:a42",
                    "/projects",
                    "/projects/project-a",
                    "/projects/project-a/pages",
                    "/projects/project-a/pages/page-a",
                    "/projects/project-a/artifacts/artifact-a",
                    "/chat/bot-a",
                    "/settings",
                    "/settings/look",
                    "/settings/bots/bot-a",
                    "/assets/index-AbCd1234.js",
                    "/favicon.svg",
                )
            ),
        ]
        for method, path, limit in served:
            with self.subTest(method=method, path=path):
                self.assertEqual(door_answer(caddyfile, method, path), (QD_WEB, limit))

    def test_unlisted_neighbour_paths_and_methods_are_refused_at_the_door(self) -> None:
        refused = [
            ("GET", "/captain/api/session", 404),
            ("POST", "/captain/api/session", 404),
            ("GET", "/captain", 404),
            ("GET", "/captain/", 404),
            ("GET", "/captain/api", 404),
            ("GET", "/captain/api/metadata", 404),
            ("GET", "/captain/fleets/machine-a", 404),
            ("GET", "/captain/eventsource", 404),
            ("GET", "/captain/mail", 404),
            ("GET", "/mail", 404),
            ("POST", f"/captain/asks/{LEDGER}:3:a42/void", 404),
            ("POST", "/captain/api/machines/machine-a/unfence", 404),
            ("POST", f"/captain/api/ledgers/{LEDGER}", 404),
            ("GET", "/captain/api/credentials/0123456789abcdef", 404),
            ("GET", "/bot", 404),
            ("GET", "/bot/", 404),
            ("POST", "/bot/chat", 404),
            ("POST", "/bot/fleet", 404),
            ("GET", "/bot/fleet/commands/machine-a", 404),
            ("GET", "/chat", 404),
            ("GET", "/queues", 404),
            ("GET", "/lanes", 404),
            ("GET", "/assets", 404),
            ("GET", "/settingsx", 404),
            ("GET", "/index.html", 404),
            ("GET", "/example/report.html", 404),
            ("GET", "/favicon.ico", 404),
            ("POST", "/", 405),
            ("POST", "/queue", 405),
            ("PUT", "/captain/api/meta", 405),
            ("PATCH", "/captain/api/preferences", 405),
            ("POST", "/captain/events", 405),
            ("POST", "/bot/fleet/commands", 405),
            ("GET", "/bot/media", 405),
            ("GET", "/bot/media/plan", 405),
            ("GET", f"/bot/media/{SHA256}", 405),
            ("GET", "/captain/media", 405),
            ("DELETE", f"/captain/media/{SHA256}", 405),
            ("POST", "/captain/api/chat/bot-a", 405),
            ("GET", f"/captain/asks/{LEDGER}:3:a42/rank", 405),
            ("GET", "/captain/api/machines/machine-a/fence", 405),
        ]
        for name, caddyfile in renders().items():
            for method, path, status in refused:
                with self.subTest(render=name, method=method, path=path):
                    self.assertEqual(door_answer(caddyfile, method, path), status)

    def test_body_limits_are_the_ones_the_server_enforces(self) -> None:
        policy = door_policy.load_policy(POLICY)
        hosted = [route for route in policy["frontProxy"]["routes"] if route["upstream"] == "qd-web"]
        limited: dict[str, list[str]] = {}
        for route in hosted:
            with self.subTest(matcher=route["matcher"]):
                self.assertEqual("maxBody" in route, bool({"POST", "PUT"} & set(route["methods"])))
            if "maxBody" in route:
                limited.setdefault(route["maxBody"], []).append(route["path"])
        self.assertEqual(set(limited), {"1MiB", "16KiB", "128KiB", "20MiB"})
        self.assertEqual(limited["20MiB"], ["/bot/media", "/captain/media"])
        self.assertEqual(limited["128KiB"], ["/captain/api/chat", "/captain/api/chat/*/send"])
        self.assertEqual(
            limited["1MiB"],
            [
                "/bot/chat/receipt",
                "/bot/fleet/snapshot",
                "/bot/fleet/answer-receipt",
                "/bot/media/plan",
                "/bot/media/*/complete",
            ],
        )
        for caddyfile in renders().values():
            self.assertEqual(caddyfile.count("max_size 20MiB"), 2)
            self.assertEqual(caddyfile.count("max_size 1MiB"), 5)

    def test_the_two_event_streams_pass_with_no_body_limit_buffer_or_timeout(self) -> None:
        for caddyfile in renders().values():
            self.assertEqual(door_answer(caddyfile, "GET", "/bot/fleet/commands"), (QD_WEB, None))
            for directive in ("flush_interval", "timeout", "buffer"):
                self.assertNotIn(directive, caddyfile)
        self.assertEqual(door_answer(renders()["default"], "GET", "/captain/events"), (QD_WEB, None))

    def test_a_wildcard_is_one_path_part_or_one_named_subtree_of_qd_web(self) -> None:
        policy = door_policy.load_policy(POLICY)
        caddyfile = door_policy.build_caddyfile(policy)
        self.assertIn(
            "        @bot_media_head {\n            method HEAD\n            path /bot/media/*\n        }\n",
            caddyfile,
        )
        wild = [route for route in policy["frontProxy"]["routes"] if "*" in route["path"]]
        self.assertEqual({route["upstream"] for route in wild}, {"qd-web"})
        self.assertEqual(
            [route["path"] for route in wild if is_subtree(route["path"])],
            [
                "/bot/media/*",
                "/captain/cards/*",
                "/captain/api/chat/*",
                "/captain/media/*",
                "/queue/*",
                "/lanes/*",
                "/projects/*",
                "/chat/*",
                "/settings/*",
                "/assets/*",
            ],
        )
        self.assertEqual(
            [route["path"] for route in wild if not is_subtree(route["path"])],
            [
                "/bot/media/*/complete",
                "/captain/cards/*/answer",
                "/captain/cards/*/comments",
                "/captain/asks/*/rank",
                "/captain/asks/*/fetch-proof",
                "/captain/api/chat/*/send",
                "/captain/api/chat/*/forward",
                "/captain/api/credentials/*/revoke",
                "/captain/api/machines/*/fence",
                "/captain/api/ledgers/*/assign-epoch",
            ],
        )
        for route in wild:
            self.assertEqual(route["path"].count("*"), 1)
        for broad in ("path /bot/*", "path /captain/*", "path /captain/api/*", "path /*"):
            self.assertNotIn(broad, caddyfile)
        known = next(line for line in caddyfile.splitlines() if line.startswith("            path /.well-known/jmap "))
        self.assertIn(" /bot/media /bot/media/*", known)

    def test_a_policy_without_the_hosted_routes_or_with_a_mail_path_is_refused(self) -> None:
        original = door_policy.load_policy(POLICY)
        paths = [route["path"] for route in original["frontProxy"]["routes"]]
        self.assertEqual(
            [path for path in paths if path == "/mail" or path.startswith(("/mail/", "/captain/mail"))],
            [],
        )

        def route(value: dict[str, Any], matcher: str) -> dict[str, Any]:
            found: dict[str, Any] = next(
                entry for entry in value["frontProxy"]["routes"] if entry["matcher"] == matcher
            )
            return found

        def added(path: str) -> Change:
            return lambda value: value["frontProxy"]["routes"].append(
                {
                    "matcher": "extra",
                    "methods": ["GET"],
                    "path": path,
                    "upstream": "qd-web",
                    "reason": "extra",
                }
            )

        changes: dict[str, Change] = {
            "no hosted routes": lambda value: value["frontProxy"].update(
                routes=[entry for entry in value["frontProxy"]["routes"] if entry["upstream"] != "qd-web"]
            ),
            "one bot route missing": lambda value: value["frontProxy"]["routes"].remove(
                route(value, "bot_fleet_commands")
            ),
            "larger receipt": lambda value: route(value, "bot_chat_receipt").update(maxBody="20MiB"),
            "larger snapshot": lambda value: route(value, "bot_fleet_snapshot").update(maxBody="2MiB"),
            "smaller media": lambda value: route(value, "bot_media_upload").update(maxBody="1MiB"),
            "unbounded media": lambda value: route(value, "bot_media_upload").pop("maxBody"),
            "media read": lambda value: route(value, "bot_media_head").update(methods=["GET", "HEAD"]),
            "other upstream": lambda value: route(value, "bot_fleet_answer_receipt").update(upstream="approval"),
            "no media plan": lambda value: value["frontProxy"]["routes"].remove(route(value, "bot_media_plan")),
            "no event stream": lambda value: value["frontProxy"]["routes"].remove(route(value, "captain_events")),
            "no app page": lambda value: value["frontProxy"]["routes"].remove(route(value, "app_root")),
            "larger send": lambda value: route(value, "captain_chat_send").update(maxBody="20MiB"),
            "larger answer": lambda value: route(value, "captain_card_answer").update(maxBody="128KiB"),
            "smaller captain media": lambda value: route(value, "captain_media_upload").update(maxBody="16KiB"),
            "unbounded captain media": lambda value: route(value, "captain_media_upload").pop("maxBody"),
            "unbounded credentials": lambda value: route(value, "captain_credentials").pop("maxBody"),
            "captain media write": lambda value: route(value, "captain_media").update(methods=["GET", "HEAD", "PUT"]),
            "preferences by post": lambda value: route(value, "captain_preferences").update(methods=["GET", "POST"]),
            "app page write": lambda value: route(value, "app_root").update(methods=["GET", "HEAD", "POST"]),
            "captain routes to approval": lambda value: route(value, "captain_credentials").update(upstream="approval"),
            "every bot path": added("/bot/*"),
            "every captain path": added("/captain/*"),
            "every captain api path": added("/captain/api/*"),
            "every path": added("/*"),
            "local session bootstrap": added("/captain/api/session"),
            "app index file": added("/index.html"),
            "mail list": added("/captain/mail"),
            "mail thread": added("/captain/mail/*"),
            "mail page": added("/mail"),
            "mail thread page": added("/mail/*"),
        }
        for name, change in changes.items():
            unsafe = copy.deepcopy(original)
            change(unsafe)
            with self.subTest(name=name):
                self.assertRaises(
                    door_policy.PolicyError,
                    door_policy.validate_policy,
                    unsafe,
                )
                self.assertRaises(
                    door_policy.PolicyError,
                    door_policy.build_caddyfile,
                    unsafe,
                )

    def test_client_failures_ban_the_client_and_never_caddy(self) -> None:
        policy = door_policy.load_policy(POLICY)
        trusted = ipaddress.ip_network(door_policy.trusted_caddy_network(policy))
        endpoints = policy["deployment"]["endpoints"]
        caddy = ipaddress.ip_address(endpoints["caddy"]["address"])
        client = ipaddress.ip_address("192.0.2.23")
        self.assertIn(caddy, trusted)

        def remote_address(peer: Address, presented: Address) -> Address:
            if peer != caddy or peer not in trusted:
                raise door_policy.PolicyError("untrusted PROXY protocol peer")
            return presented

        counts: dict[Address, int] = {}
        for _ in range(policy["singletons"]["Security"]["authBanRate"]["count"]):
            peer = remote_address(caddy, client)
            counts[peer] = counts.get(peer, 0) + 1
        self.assertEqual(counts[client], 5)
        self.assertNotIn(caddy, counts)
        with self.assertRaises(door_policy.PolicyError):
            remote_address(
                ipaddress.ip_address(endpoints["join"]["address"]),
                client,
            )
        self.assertEqual(
            door_policy.trusted_caddy_network(policy),
            f"{endpoints['caddy']['address']}/32",
        )
        self.assertTrue(policy["frontProxy"]["applicationForwarding"]["rejectUntrustedForwarding"])

    def test_readback_must_match_every_security_control(self) -> None:
        policy = door_policy.load_policy(POLICY)
        calls = door_policy.build_management_calls(
            policy,
            current_listener_ids=[],
            current_event_ids=[],
            current_script_ids=[],
            current_application_ids=["application-a", "application-b"],
            domain_id="domain-1",
        )
        readback = copy.deepcopy(policy["singletons"])
        readback["EventTracingLevel"] = [{"id": "event-id", **policy["eventLevels"][0]}]
        readback["SieveSystemScript"] = [{"id": "script-id", **policy["senderPolicy"]["systemScript"]}]
        readback["Domain"] = {"id": "domain-1", "name": policy["mailDomain"], **policy["localDomainPolicy"]}
        readback["Application"] = [
            {"id": identifier, **policy["webUi"]} for identifier in ("application-a", "application-b")
        ]
        readback["NetworkListener"] = [
            {"id": f"listener-{index}", **listener} for index, listener in enumerate(calls[-1][1]["create"].values())
        ]
        door_policy.verify_readback(policy, readback)
        live_shape = copy.deepcopy(readback)
        trusted = live_shape["NetworkListener"][0]["overrideProxyTrustedNetworks"]
        address = next(iter(trusted)).removesuffix("/32")
        live_shape["NetworkListener"][0]["overrideProxyTrustedNetworks"] = {address: True}
        door_policy.verify_readback(policy, live_shape)

        unsafe = copy.deepcopy(readback)
        unsafe["NetworkListener"][0]["overrideProxyTrustedNetworks"] = {policy["deployment"]["serviceNetwork"]: True}
        with self.assertRaisesRegex(door_policy.PolicyError, "readback"):
            door_policy.verify_readback(policy, unsafe)

        unsafe = copy.deepcopy(readback)
        unsafe["Domain"]["allowRelaying"] = True
        with self.assertRaisesRegex(door_policy.PolicyError, "readback"):
            door_policy.verify_readback(policy, unsafe)

        unsafe = copy.deepcopy(readback)
        unsafe["Application"][0].pop("enable")
        with self.assertRaisesRegex(door_policy.PolicyError, "readback Application"):
            door_policy.verify_readback(policy, unsafe)

        unsafe = copy.deepcopy(readback)
        unsafe["Application"] = []
        with self.assertRaisesRegex(door_policy.PolicyError, "readback Application"):
            door_policy.verify_readback(policy, unsafe)

    def test_unsafe_policy_variants_fail_closed(self) -> None:
        original = door_policy.load_policy(POLICY)
        mutations = []

        def mutated(change: Change) -> None:
            value = copy.deepcopy(original)
            change(value)
            mutations.append(value)

        mutated(lambda value: value["frontProxy"].update(port80=True))
        mutated(lambda value: value["frontProxy"]["certificate"].update(disableHttpChallenge=False))
        mutated(lambda value: value.update(publicUrl="https://other.invalid"))
        mutated(
            lambda value: value["frontProxy"]["routes"].append(
                {"methods": ["GET"], "path": "/jmap/*", "upstream": "stalwart", "reason": "broad"}
            )
        )
        mutated(lambda value: value["listeners"][0].update(scope="public-dual-stack"))
        mutated(lambda value: value["listeners"][0].update(useTls=True, implicitTls=True))
        mutated(
            lambda value: value["deployment"]["endpoints"]["join"].update(
                address=value["deployment"]["endpoints"]["caddy"]["address"]
            )
        )
        mutated(
            lambda value: value["deployment"]["endpoints"]["admin"].update(
                address=value["deployment"]["endpoints"]["join"]["address"]
            )
        )
        mutated(lambda value: value["singletons"]["Http"]["allowedEndpoints"].update(else_="200"))
        mutated(lambda value: value["singletons"]["Security"].update(authBanRate=None))
        mutated(lambda value: value["singletons"]["MtaStageRcpt"]["allowRelaying"].update(else_="true"))
        mutated(lambda value: value["botApiKey"]["permissions"].append("sysAccountGet"))
        mutated(lambda value: value["accountQuotas"].pop("maxDiskQuota"))
        mutated(lambda value: value["senderPolicy"]["systemScript"].update(isActive=False))
        mutated(lambda value: value["localDomainPolicy"].update(allowRelaying=True))
        mutated(lambda value: value["webUi"].update(resourceUrl="https://example.invalid/webui.zip"))
        mutated(lambda value: value["webUi"].update(enable=True))

        self.assertEqual(len(mutations), 17)
        for unsafe in mutations:
            with self.subTest(unsafe=unsafe), self.assertRaises(door_policy.PolicyError):
                door_policy.validate_policy(unsafe)


if __name__ == "__main__":
    unittest.main(verbosity=2)
