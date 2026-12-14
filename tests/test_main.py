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
