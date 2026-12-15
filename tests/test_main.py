import json
import unittest
from pathlib import Path

import main as m

WATCH = {"name": "T", "url": "https://in.bookmyshow.com/movies/hyderabad/"
         "x/buytickets/ET00523251", "theatres": [], "languages": [],
         "times": [], "dates": []}


class FakeSession:
    def warm_up(self, *a):
        pass


def discovery_payload(pairs):
    return {"data": {"topStickyWidgets": [
        {"type": "horizontal-block-list", "data": [
            {"id": dc, "styleId": style,
             "data": [{"text": "MON"}, {"text": "15"}, {"text": "DEC"}]}
            for dc, style in pairs]}],
        "bottomSheetData": {}}}


def shows_payload(date_code, avail="3"):
    return {"data": {"showtimeWidgets": [
        {"type": "groupList", "data": [
            {"type": "venueGroup", "data": [
                {"type": "venue-card",
                 "additionalData": {"venueName": "PVR Forum",
                                    "venueCode": "PV1"},
                 "showtimes": [
                     {"title": "10:30 AM",
                      "additionalData": {
                          "showDateCode": date_code, "sessionId": "S1",
                          "showTimeCode": "1030", "attributes": "HINDI 2D",
                          "categories": [
                              {"priceDesc": "GOLD", "curPrice": "450",
                               "availStatus": avail}]}}]}]}]}]}}


def router(routes):
    def fetch(session, region, event, date_code, slug, referer):
        result = routes[date_code]
        if isinstance(result, Exception):
            raise result
        return result
    return fetch


class Recorder:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, title, text):
        self.calls.append((title, text))
        return [("fake", self.ok)]


OLD_SHOW = {"venue": "PVR Forum", "time": "9:00 AM", "date": "20261215",
            "cat": "GOLD", "price": "400", "status": "0"}
OLD = {"dates": {"20261215": "NOT_OPEN"},
       "shows": {"PV1|S0|20261215|GOLD": OLD_SHOW},
       "failures": 0, "baseline_sent": True}


class TestRunWatch(unittest.TestCase):
    def run_watch(self, old, routes, send=None):
        # run_watch copies old entry dicts shallowly; pass a deep copy
        old = json.loads(json.dumps(old)) if old else None
        return m.run_watch(WATCH, FakeSession(), old,
                           fetch=router(routes),
                           send=send or Recorder())

    def test_blocked_403_preserves_state_and_counts_failure(self):
        send = Recorder()
        entry, out = self.run_watch(
            OLD, {"": m.FetchError(403, "blocked")}, send)
        self.assertTrue(out["total_failure"])
        self.assertEqual(entry["shows"], OLD["shows"])
        self.assertEqual(entry["dates"], OLD["dates"])
        self.assertEqual(entry["failures"], 1)
        self.assertIn("FAILING", send.calls[0][0])

    def test_date_opening_and_new_show_alert(self):
        send = Recorder()
        routes = {"": discovery_payload([("20261215", "date-selected")]),
                  "20261215": shows_payload("20261215")}
        entry, out = self.run_watch(OLD, routes, send)
        self.assertFalse(out["total_failure"])
        self.assertTrue(any("DATE OPENED" in c for c in out["changes"]))
        self.assertTrue(any("NEW SHOW" in c for c in out["changes"]))
        self.assertEqual(len(send.calls), 1)

    def test_partial_failure_keeps_old_shows_for_failed_date(self):
        routes = {"": discovery_payload(
            [("20261215", "date-selected"),
             ("20261216", "date-selected")]),
            "20261215": m.FetchError(403),
            "20261216": shows_payload("20261216")}
        entry, out = self.run_watch(OLD, routes)
        self.assertTrue(out["degraded"])
        self.assertIn("PV1|S0|20261215|GOLD", entry["shows"])
        self.assertIn("PV1|S1|20261216|GOLD", entry["shows"])

    def test_first_run_sends_baseline_without_change_spam(self):
        send = Recorder()
        routes = {"": discovery_payload([("20261215", "date-disabled")])}
        entry, out = self.run_watch(None, routes, send)
        self.assertEqual(out["changes"], [])
        self.assertTrue(entry["baseline_sent"])
        self.assertEqual(len(send.calls), 1)
        self.assertIn("Watching", send.calls[0][1])


class TestFormatsAndFromDate(unittest.TestCase):
    SHOW = {"venue_name": "ALLU Cinemas: Kokapet",
            "screen_attr": "LASER 4K ATMOS", "date_code": "20261221",
            "time_code": "1645", "categories": []}

    def test_format_filter_matches_screen_attr(self):
        self.assertEqual(m.filter_shows([self.SHOW],
                                        {"formats": ["DOLBY"]}), [])
        self.assertEqual(m.filter_shows([self.SHOW],
                                        {"formats": ["DOLBY", "ATMOS"]}),
                         [self.SHOW])

    def test_from_date_excludes_earlier_shows(self):
        self.assertEqual(m.filter_shows([self.SHOW],
                                        {"from_date": "20261222"}), [])

    def test_before9pm_filter_keeps_earlier_shows_only(self):
        watch = {"times": ["before9pm"]}
        for code in ("0930", "1930", "2059"):
            show = dict(self.SHOW, time_code=code)
            self.assertEqual(m.filter_shows([show], watch), [show])
        for code in ("2100", "2310"):
            show = dict(self.SHOW, time_code=code)
            self.assertEqual(m.filter_shows([show], watch), [])

    def test_run_watch_never_fetches_before_from_date(self):
        watch = dict(WATCH, from_date="20261221")
        old = {"dates": {"20261220": "NOT_OPEN",
                         "20261221": "NOT_OPEN"},
               "shows": {}, "failures": 0, "baseline_sent": True}
        routes = {"": discovery_payload(
            [("20261220", "date-selected"),
             ("20261221", "date-selected")]),
            "20261221": shows_payload("20261221")}
        entry, out = m.run_watch(
            watch, FakeSession(), json.loads(json.dumps(old)),
            fetch=router(routes), send=Recorder())
        self.assertEqual(entry["dates"], {"20261221": "BOOKABLE"})
        self.assertTrue(all(k.split("|")[2] == "20261221"
                            for k in entry["shows"]))


class StubSession:
    def __init__(self):
        self.calls = []
        self._cache = {}

    def get(self, url, headers=None, params=None):
        self.calls.append(dict(params or {}))
        return 200, b'{"data": {}}'


class TestFetchCache(unittest.TestCase):
    def test_fetch_json_reuses_payload_within_session(self):
        session = StubSession()
        region = ("HYD", "hyderabad", "17.385", "78.487", "tep")
        first = m.fetch_json(session, region, "ET1", "20261221",
                             "hyderabad", "hyderabad")
        second = m.fetch_json(session, region, "ET1", "20261221",
                              "hyderabad", "hyderabad")
        m.fetch_json(session, region, "ET1", "", "hyderabad", "hyderabad")
        self.assertEqual(first, {"data": {}})
        self.assertEqual(second, first)
        self.assertEqual(len(session.calls), 2)


class TestLiveFixture(unittest.TestCase):
    def test_captured_payload_dates_are_not_open(self):
        data = json.loads((Path(__file__).parent / "fixtures"
                           / "discovery_notopen.json").read_text())
        dates = m.parse_dates(data)
        self.assertEqual(len(dates), 7)
        self.assertTrue(all(d["status"] == "NOT_OPEN" for d in dates))
        self.assertEqual(m.parse_shows(data), [])


if __name__ == "__main__":
    unittest.main()
