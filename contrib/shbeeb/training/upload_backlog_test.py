"""participant.upload_backlog: which of our own files are stuck behind a slow upload."""
import participant as part


def f(h, own=True, have=True, size=100, req=1, served=0):
    return {"hash": h, "own": own, "have": have, "size": size, "requested_groups": req, "served_bytes": served}


def test_backlog():
    files = [f("a"),                       # asked for, nothing sent: stuck
             f("b", served=60),            # half sent: stuck
             f("c", served=100),           # one full copy went out: fine
             f("d", req=0),                # nobody asked: fine (nobody needed it, or got it elsewhere)
             f("e", own=False),            # not ours
             f("g", have=False)]           # we don't have it
    assert [x["hash"] for x in part.upload_backlog(files)] == ["a", "b"]


def test_old_node_reports_nothing():
    assert part.upload_backlog([{"hash": "a", "size": 5, "have": True}]) == []


if __name__ == "__main__":
    test_backlog(); test_old_node_reports_nothing(); print("upload_backlog_test PASS")
