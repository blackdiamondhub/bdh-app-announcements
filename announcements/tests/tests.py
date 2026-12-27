import os
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from announcements import buttons, homepage
from bdh_sdk.speakers import AnnounceError
from bdh_sdk.storage import app_state

SPEAKERS = [("media_player.kitchen", "Kitchen (Sonos)"), ("media_player.echo_up", "Upstairs (Alexa)")]
ENV = {"BDH_ANNOUNCEMENTS_SPEAKERS": "media_player.kitchen,media_player.echo_up",
       "BDH_ANNOUNCEMENTS_VOLUME": "35", "BDH_ANNOUNCEMENTS_CHIME": "kalimba"}


def _statuses(**override):
    """A fake ``announce(..., detail=True)``: every speaker played unless ``override`` says otherwise."""
    def fake(message, speakers, *args, **kwargs):
        assert kwargs.get("detail") is True, "announcements must ask for detail=True"
        return {s: override.get(s.replace(".", "_").replace(":", "_"), "played") for s in speakers}
    return fake


def _fields(title="Dinner", message="Dinner's ready!", **kw):
    return buttons.clean(title, kw.get("icon", "utensils"), message,
                         kw.get("mode", "all"), kw.get("picked", []))


class ButtonStoreTests(TestCase):
    def test_add_update_move_delete(self):
        a = buttons.add(_fields())
        b = buttons.add(_fields("Car", "Time to go!", icon="car"))
        self.assertEqual([x["title"] for x in buttons.load()], ["Dinner", "Car"])
        buttons.move(b["id"], -1)
        self.assertEqual([x["title"] for x in buttons.load()], ["Car", "Dinner"])
        buttons.move(b["id"], -1)  # already first
        self.assertEqual(buttons.load()[0]["id"], b["id"])
        buttons.update(a["id"], _fields("Supper", "Supper time", mode="pick", picked=["media_player.kitchen"]))
        self.assertEqual(buttons.find(a["id"])["speakers"], ["media_player.kitchen"])
        buttons.delete(b["id"])
        self.assertEqual([x["title"] for x in buttons.load()], ["Supper"])

    def test_clean_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            buttons.clean("", "car", "hi", "all", [])
        with self.assertRaises(ValueError):
            buttons.clean("x", "car", "   ", "all", [])
        with self.assertRaises(ValueError):
            buttons.clean("x", "car", "hi", "pick", [])
        self.assertEqual(buttons.clean("x", "<script>", "hi", "all", [])["icon"], buttons.DEFAULT_ICON)

    def test_message_is_capped_at_the_sdk_limit(self):
        self.assertEqual(buttons.MAX_MESSAGE, 200)
        self.assertEqual(len(buttons.clean("x", "car", "a" * 200, "all", [])["message"]), 200)
        with self.assertRaisesRegex(ValueError, "200 characters"):
            buttons.clean("x", "car", "a" * 201, "all", [])

    def test_button_limit(self):
        for n in range(buttons.MAX_BUTTONS):
            buttons.add(_fields(f"B{n}"))
        with self.assertRaises(ValueError):
            buttons.add(_fields("one too many"))


@patch.dict(os.environ, ENV)
@patch("bdh_sdk.speakers.list_speakers", new=lambda: SPEAKERS)
class ShortcutTests(TestCase):
    def setUp(self):
        buttons.forget_speakers()
        self.addCleanup(buttons.forget_speakers)

    def test_every_button_is_a_shortcut_in_order(self):
        a = buttons.add(_fields())
        b = buttons.add(_fields("Car", "Time to go!", icon="car"))
        sc = homepage.shortcuts()
        self.assertEqual([s.id for s in sc], [a["id"], b["id"]])
        self.assertEqual(sc[1].icon, "fa-solid fa-car")
        self.assertLess(sc[0].order, sc[1].order)
        self.assertIn("guest", sc[0].modes)

    @patch("bdh_sdk.speakers.announce", side_effect=_statuses())
    def test_run_plays_on_all_speakers(self, announce):
        a = buttons.add(_fields())
        self.assertEqual(homepage.run_shortcut(a["id"]), "Announced on 2 speakers")
        announce.assert_called_once_with("Dinner's ready!", ["media_player.kitchen", "media_player.echo_up"],
                                         volume=35, chime="kalimba", voice=None, detail=True)

    @patch("bdh_sdk.speakers.announce", side_effect=_statuses(media_player_echo_up="failed"))
    def test_run_reports_failures_and_uses_own_speakers(self, announce):
        a = buttons.add(_fields(mode="pick", picked=["media_player.kitchen", "media_player.echo_up"]))
        self.assertEqual(homepage.run_shortcut(a["id"]), "Announced on 1 speaker, 1 didn't respond")

    @patch("bdh_sdk.speakers.announce")
    def test_run_without_speakers_fails_clearly(self, announce):
        a = buttons.add(_fields())
        with patch.dict(os.environ, {"BDH_ANNOUNCEMENTS_SPEAKERS": ""}):
            with self.assertRaises(AnnounceError):
                homepage.run_shortcut(a["id"])
        announce.assert_not_called()

    @patch("bdh_sdk.speakers.announce", side_effect=_statuses())
    def test_no_chime(self, announce):
        a = buttons.add(_fields())
        with patch.dict(os.environ, {"BDH_ANNOUNCEMENTS_CHIME": "none"}):
            homepage.run_shortcut(a["id"])
        self.assertIsNone(announce.call_args.kwargs["chime"])

    def test_unknown_shortcut(self):
        with self.assertRaises(LookupError):
            homepage.run_shortcut("nope")


@patch.dict(os.environ, ENV)
class UnplayableShortcutTests(TestCase):
    """Buttons that could only fail aren't offered on the homepage."""

    def setUp(self):
        buttons.forget_speakers()
        self.addCleanup(buttons.forget_speakers)

    def ids(self):
        return [s.id for s in homepage.shortcuts()]

    @patch("bdh_sdk.speakers.list_speakers",
           side_effect=RuntimeError("Home Assistant isn't set up (Settings → Home Assistant)"))
    def test_hub_without_home_assistant_offers_none(self, _ls):
        buttons.add(_fields())
        buttons.add(_fields(mode="pick", picked=["media_player.kitchen"]))
        self.assertEqual(self.ids(), [])

    @patch("bdh_sdk.speakers.list_speakers", return_value=SPEAKERS)
    def test_button_whose_speakers_are_gone_is_hidden(self, _ls):
        gone = buttons.add(_fields(mode="pick", picked=["media_player.attic"]))
        some = buttons.add(_fields(mode="pick", picked=["media_player.attic", "media_player.kitchen"]))
        everywhere = buttons.add(_fields())
        self.assertEqual(self.ids(), [some["id"], everywhere["id"]])
        self.assertNotIn(gone["id"], self.ids())

    @patch("bdh_sdk.speakers.list_speakers", return_value=SPEAKERS)
    def test_all_speakers_button_needs_the_all_speakers_setting(self, _ls):
        buttons.add(_fields())
        with patch.dict(os.environ, {"BDH_ANNOUNCEMENTS_SPEAKERS": ""}):
            self.assertEqual(self.ids(), [])

    @patch("bdh_sdk.speakers.list_speakers", return_value=SPEAKERS)
    def test_home_assistant_blip_keeps_the_buttons(self, ls):
        a = buttons.add(_fields())
        self.assertEqual(self.ids(), [a["id"]])
        ls.side_effect = RuntimeError("Home Assistant unreachable: timed out")
        with patch("announcements.buttons.time.monotonic", return_value=time.monotonic() + 3600):
            self.assertEqual(self.ids(), [a["id"]])
        self.assertEqual(ls.call_count, 2)

    @patch("bdh_sdk.speakers.list_speakers", return_value=SPEAKERS)
    def test_speakers_are_looked_up_at_most_once_a_minute(self, ls):
        buttons.add(_fields())
        self.ids()
        self.ids()
        self.assertEqual(ls.call_count, 1)


@patch.dict(os.environ, ENV)
@patch("bdh_sdk.speakers.list_speakers", return_value=SPEAKERS)
class ButtonsPageTests(TestCase):
    def setUp(self):
        self.url = reverse("announcements_buttons")
        self.admin = get_user_model().objects.create_user("admin", password="x", is_staff=True)

    def test_admin_only(self, _ls):
        self.assertEqual(self.client.get(self.url).status_code, 404)
        get_user_model().objects.create_user("kid", password="x")
        self.client.login(username="kid", password="x")
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_add_edit_reorder_delete(self, _ls):
        self.client.force_login(self.admin)
        r = self.client.post(self.url, {"action": "add", "title": "Dinner", "icon": "utensils",
                                        "message": "Dinner's ready!", "play_on": "all"}, follow=True)
        self.assertContains(r, "Added Dinner.")
        self.assertContains(r, "Kitchen (Sonos)")
        self.client.post(self.url, {"action": "add", "title": "Car", "icon": "car",
                                    "message": "Car's leaving", "play_on": "pick",
                                    "speakers": ["media_player.echo_up"]})
        dinner, car = buttons.load()
        self.assertEqual(car["speakers"], ["media_player.echo_up"])
        r = self.client.get(self.url)
        self.assertContains(r, "Upstairs")  # "where" summary for the Car button

        self.client.post(self.url, {"action": "save", "id": dinner["id"], "title": "Supper",
                                    "icon": "bell", "message": "Supper!", "play_on": "all"})
        self.assertEqual(buttons.find(dinner["id"])["title"], "Supper")
        self.client.post(self.url, {"action": "down", "id": dinner["id"]})
        self.assertEqual([b["id"] for b in buttons.load()], [car["id"], dinner["id"]])
        r = self.client.post(self.url, {"action": "delete", "id": car["id"]}, follow=True)
        self.assertContains(r, "Removed Car.")
        self.assertEqual(len(buttons.load()), 1)

    def test_bad_add_keeps_the_form(self, _ls):
        self.client.force_login(self.admin)
        r = self.client.post(self.url, {"action": "add", "title": "Dinner", "icon": "utensils",
                                        "message": "", "play_on": "all"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "needs something to say")
        self.assertContains(r, 'value="Dinner"')
        self.assertEqual(buttons.load(), [])

    @patch("bdh_sdk.speakers.announce", side_effect=_statuses())
    def test_test_button_plays_the_form(self, announce, _ls):
        self.client.force_login(self.admin)
        b = buttons.add(_fields())
        r = self.client.post(self.url, {"action": "test", "id": b["id"], "title": "Dinner", "icon": "utensils",
                                        "message": "Edited text", "play_on": "all"}, follow=True)
        self.assertContains(r, "Dinner: Announced on 2 speakers.")
        self.assertEqual(announce.call_args.args[0], "Edited text")
        self.assertEqual(buttons.find(b["id"])["message"], "Dinner's ready!")

    @patch("bdh_sdk.speakers.announce", side_effect=AnnounceError("Home Assistant is unreachable"))
    def test_test_failure_is_shown(self, _announce, _ls):
        self.client.force_login(self.admin)
        b = buttons.add(_fields())
        r = self.client.post(self.url, {"action": "test", "id": b["id"]}, follow=True)
        self.assertContains(r, "Couldn&#x27;t play Dinner: Home Assistant is unreachable")

    def test_page_survives_ha_down(self, ls):
        ls.side_effect = RuntimeError("down")
        self.client.force_login(self.admin)
        buttons.add(_fields(mode="pick", picked=["media_player.kitchen"]))
        r = self.client.get(self.url)
        self.assertContains(r, "Couldn&#x27;t reach the hub to list speakers")
        self.assertNotContains(r, "Not on homepage")  # an outage isn't the button's fault

    def test_page_explains_a_hub_without_home_assistant(self, ls):
        ls.side_effect = RuntimeError("Home Assistant isn't set up (Settings → Home Assistant)")
        self.client.force_login(self.admin)
        r = self.client.get(self.url)
        self.assertContains(r, "Home Assistant isn&#x27;t set up on this hub")
        self.assertContains(r, "aren't shown on the homepage")

    def test_page_flags_buttons_hidden_from_the_homepage(self, _ls):
        self.client.force_login(self.admin)
        buttons.add(_fields("Attic", mode="pick", picked=["media_player.attic"]))
        buttons.add(_fields("Kitchen", mode="pick", picked=["media_player.kitchen"]))
        r = self.client.get(self.url)
        self.assertContains(r, "Not on homepage: no speakers found", count=1)


ROWS = [
    {"id": "sonos:RINCON_K", "legacy_id": "media_player.kitchen", "name": "Kitchen", "kind": "sonos",
     "caps": {"audio": True, "duck": True, "text": False, "volume": True}, "online": True},
    {"id": "sonos:RINCON_D", "legacy_id": None, "name": "Deck", "kind": "sonos",
     "caps": {"audio": True, "duck": True, "text": False, "volume": True}, "online": True},
]


class NativeIdTests(TestCase):
    """Saved Home Assistant speaker ids become the hub's native ids, through the broker."""

    def setUp(self):
        from bdh_sdk import rpc
        from bdh_sdk import speakers as sp
        from bdh_sdk.testing import FakeBroker

        from announcements.plugin import spec

        buttons.forget_speakers()
        self.addCleanup(buttons.forget_speakers)
        self.broker = FakeBroker.for_plugin(spec)
        self.broker.start()
        self.addCleanup(self.broker.stop)
        self.broker.speakers = [dict(r) for r in ROWS]
        # Only the speakers go through the broker, the way an app in its own
        # container reaches them; the app's state stays in the test database.
        self.addCleanup(sp.set_backend, sp._backend)
        sp.set_backend(rpc.SpeakersBackend(rpc.Client(self.broker.url, self.broker.token)))

    def saved(self, *buttons_):
        buttons.save([
            {"id": f"b{n}", "title": "Dinner", "icon": "bell", "message": "Dinner!", "speakers": sp}
            for n, sp in enumerate(buttons_)])

    def stored(self):
        return [b["speakers"] for b in app_state("announcements").get("buttons")]

    def devices_calls(self):
        return len(self.broker.ops("speakers.devices"))

    def test_legacy_ids_are_converted_and_saved_once(self):
        self.saved(["media_player.kitchen", "sonos:RINCON_D", "media_player.gone"], None,
                   ["media_player.kitchen", "sonos:RINCON_K"])
        self.assertEqual([b["speakers"] for b in buttons.load()],
                         [["sonos:RINCON_K", "sonos:RINCON_D", "media_player.gone"], None, ["sonos:RINCON_K"]])
        self.assertEqual(self.stored(),
                         [["sonos:RINCON_K", "sonos:RINCON_D", "media_player.gone"], None, ["sonos:RINCON_K"]])
        calls = self.devices_calls()
        buttons.load()
        self.assertEqual(self.devices_calls(), calls)

    def test_rpc_failure_leaves_the_buttons_and_retries_later(self):
        from bdh_sdk.testing import FakeBroker

        def down(payload):
            raise FakeBroker.Error("unavailable", "hub busy", 503)

        self.saved(["media_player.kitchen"])
        self.broker.on("speakers.devices", down)
        self.assertEqual(buttons.load()[0]["speakers"], ["media_player.kitchen"])
        self.assertEqual(self.stored(), [["media_player.kitchen"]])
        calls = self.devices_calls()
        buttons.load()  # not asked again straight away
        self.assertEqual(self.devices_calls(), calls)
        self.broker.on("speakers.devices", lambda p: [dict(r) for r in ROWS])
        with patch("announcements.buttons.time.monotonic", return_value=time.monotonic() + 3600):
            self.assertEqual(buttons.load()[0]["speakers"], ["sonos:RINCON_K"])
        self.assertEqual(self.stored(), [["sonos:RINCON_K"]])

    def test_native_ids_are_offered_shown_and_played(self):
        b = buttons.add(buttons.clean("Deck", "bell", "Come in!", "pick", ["sonos:RINCON_D", "sonos:RINCON_K"]))
        self.assertEqual([s.id for s in homepage.shortcuts()], [b["id"]])
        self.assertEqual(homepage.run_shortcut(b["id"]), "Announced on 2 speakers")
        sent = self.broker.ops("speakers.announce")[-1]
        self.assertEqual(sent["speakers"], ["sonos:RINCON_D", "sonos:RINCON_K"])
        self.assertIsNone(sent["voice"])

        admin = get_user_model().objects.create_user("admin", password="x", is_staff=True)
        self.client.force_login(admin)
        r = self.client.get(reverse("announcements_buttons"))
        self.assertContains(r, 'value="sonos:RINCON_K" checked')
        self.assertNotContains(r, 'value="media_player.kitchen"')
        self.assertNotContains(r, "Not on homepage")

    @patch.dict(os.environ, {"BDH_ANNOUNCEMENTS_SPEAKERS": "media_player.kitchen"})
    def test_legacy_all_speakers_setting_still_counts(self):
        b = buttons.add(buttons.clean("Dinner", "bell", "Dinner!", "all", []))
        self.assertEqual([s.id for s in homepage.shortcuts()], [b["id"]])


def _white_contrast(svg):
    """White's contrast on the icon's top gradient stop (WCAG relative luminance)."""
    import re
    hexes = re.findall(r'stop-color="#([0-9A-Fa-f]{6})"', svg)

    def chan(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (chan(int(hexes[0][i:i + 2], 16)) for i in (0, 2, 4))
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


class HubIconTests(SimpleTestCase):
    """The catalog's Store and Settings rows show this app by hub/icon.svg (hub #482)."""

    def test_icon_ships_in_the_package_and_follows_the_tile_rules(self):
        from importlib.resources import files
        svg = files("announcements").joinpath("static/announcements/hub/icon.svg").read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 64 64"', svg)
        self.assertIn('stroke="#fff"', svg)
        self.assertIn('stroke-width="2.6"', svg)
        self.assertNotIn("<script", svg.lower())
        self.assertGreaterEqual(_white_contrast(svg), 2.0)


SCREEN = "display:4f13207b996a6cd4"
HALL = "display:fd5e204526b00b0d"
LISTED = [("media_player.kitchen", "Kitchen (Sonos)"), (SCREEN, "Great room (Wall screen)"),
          (HALL, "Hall (Wall screen) - offline")]


@patch("bdh_sdk.speakers.list_speakers", new=lambda: LISTED)
class SummaryTests(SimpleTestCase):
    """Only ``played`` counts as announced; skips are said apart from failures (#597)."""

    def test_everything_played(self):
        self.assertEqual(buttons.summary({"media_player.kitchen": "played", SCREEN: "played"}),
                         "Announced on 2 speakers")

    def test_a_screen_quiet_overnight_is_a_skip_not_a_failure(self):
        self.assertEqual(buttons.summary({"media_player.kitchen": "played", SCREEN: "quiet"}),
                         "Announced on 1 speaker; Great room (Wall screen) is quiet overnight")

    def test_unsupported_is_skipped_by_label(self):
        # e.g. app_speaks_alerts, volume 0 or switched off: the app only sees "unsupported".
        self.assertEqual(buttons.summary({"media_player.kitchen": "played", SCREEN: "unsupported"}),
                         "Announced on 1 speaker; Great room (Wall screen) skipped")

    def test_failed_and_offline_are_the_ones_that_didnt_respond(self):
        got = buttons.summary({"media_player.kitchen": "played", SCREEN: "failed", HALL: "offline"})
        self.assertEqual(got, "Announced on 1 speaker, 2 didn't respond")

    def test_mixed_failures_and_skips(self):
        got = buttons.summary({"media_player.kitchen": "failed", SCREEN: "quiet", HALL: "quiet"})
        self.assertEqual(got, "Not announced, 1 didn't respond; Great room (Wall screen) and Hall (Wall screen) "
                              "are quiet overnight")

    def test_everything_skipped_says_so_without_raising(self):
        self.assertEqual(buttons.summary({SCREEN: "quiet"}),
                         "Not announced; Great room (Wall screen) is quiet overnight")

    def test_everything_failed_raises_as_before(self):
        # An old hub answers detail=True with {id: "failed"} for a screen it doesn't know.
        for result in ({SCREEN: "failed"}, {"media_player.kitchen": "failed", HALL: "offline"}):
            with self.subTest(result=result), self.assertRaises(AnnounceError):
                buttons.summary(result)

    def test_unknown_statuses_count_as_not_responding(self):
        self.assertEqual(buttons.summary({"media_player.kitchen": "played", SCREEN: "something_new"}),
                         "Announced on 1 speaker, 1 didn't respond")

    def test_labels_never_carry_offline_and_survive_a_listing_failure(self):
        self.assertNotIn(" - offline", buttons.summary({"media_player.kitchen": "played", HALL: "quiet"}))
        with patch("bdh_sdk.speakers.list_speakers", side_effect=RuntimeError("down")):
            self.assertEqual(buttons.summary({SCREEN: "unsupported"}), "Not announced; A speaker skipped")