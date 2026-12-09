"""Which paper sources found each paper, recorded per dataset (dataset_paper_source) and shown
on the dataset and run pages as `found_in`."""

import datetime
import sqlite3
from contextlib import closing

import pytest

import db
import llm
import search_sources as ss

USAGE = llm.Usage(10, 5, model="claude-haiku-4-5", provider="anthropic")


def work(name, source="openalex", doi=None, **extra):
    published = datetime.date.today() - datetime.timedelta(days=7)
    return {
        "id": f"{source}-{name}",
        "source": source,
        "doi": doi,
        "title": f"Paper {name} on coral reef growth",
        "year": published.year,
        "publication_date": published.isoformat(),
        "abstract": "",
        "authors": [],
        "citation_count": 0,
        **extra,
    }


@pytest.fixture
def sources(monkeypatch):
    """Every search source replaced by one that returns what the test puts under its id."""
    returns = {source_id: [] for source_id in ss.SEARCH_SOURCES_BY_ID}
    for source in ss.SEARCH_SOURCES:
        fake = ss.SearchSource(
            source.id,
            source.label,
            lambda query, from_date, to_date, limit, _id=source.id: list(returns[_id]),
            source.required_credential,
        )
        monkeypatch.setitem(ss.SEARCH_SOURCES_BY_ID, source.id, fake)
    monkeypatch.setattr("credentials.has_key", lambda name: True)
    return returns


def found_in(papers):
    return {paper["title"].split()[1]: paper["found_in"] for paper in papers}


def create(client, source_ids):
    body = {"question": "coral", "queries": ["coral reef"], "sources": source_ids}
    response = client.post("/api/datasets", json=body)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["id"]


def dataset_papers(client, dataset_id):
    return client.get(f"/api/datasets/{dataset_id}").get_json()["papers"]


class TestRecording:
    def test_a_paper_found_by_two_sources_names_both(self, client, sources):
        sources["openalex"] = [work("A", doi="https://doi.org/10.1/a"), work("B")]
        # Elsevier's results call their source "scopus"; the label is still the source id.
        sources["elsevier"] = [work("A", "scopus", doi="https://doi.org/10.1/a"), work("C", "scopus")]
        dataset_id = create(client, ["openalex", "elsevier"])
        assert found_in(dataset_papers(client, dataset_id)) == {
            "A": ["elsevier", "openalex"],
            "B": ["openalex"],
            "C": ["elsevier"],
        }

    def test_the_cached_search_results_are_not_changed(self, client, sources):
        sources["openalex"] = [work("A")]
        create(client, ["openalex"])
        assert "found_in" not in sources["openalex"][0]

    def test_a_check_for_new_papers_records_the_sources_of_new_papers_only(self, client, sources):
        sources["openalex"] = [work("A", doi="https://doi.org/10.1/a")]
        dataset_id = create(client, ["openalex", "pubmed"])
        # PubMed now also finds A (held already, so left as it is) and a new paper D.
        sources["pubmed"] = [work("A", "pubmed", doi="https://doi.org/10.1/a"), work("D", "pubmed")]
        response = client.post(f"/api/datasets/{dataset_id}/refresh")
        assert response.status_code == 200, response.get_data(as_text=True)
        assert found_in(dataset_papers(client, dataset_id)) == {"A": ["openalex"], "D": ["pubmed"]}

    def test_the_same_paper_is_labelled_per_dataset(self, client, sources):
        sources["openalex"] = [work("A", doi="https://doi.org/10.1/a")]
        first = create(client, ["openalex"])
        sources["openalex"] = []
        sources["pubmed"] = [work("A", "pubmed", doi="https://doi.org/10.1/a")]
        body = {"question": "coral again", "queries": ["coral reef"], "sources": ["pubmed"]}
        second = client.post("/api/datasets", json=body).get_json()["id"]
        assert found_in(dataset_papers(client, first)) == {"A": ["openalex"]}
        assert found_in(dataset_papers(client, second)) == {"A": ["pubmed"]}

    def test_the_background_search_records_them_too(self, client, sources, fake_llm):
        import jobs

        fake_llm.respond = lambda system, user, schema: {"title": "Coral", "queries": ["coral reef growth"]}
        sources["openalex"] = [work("A")]
        sources["pubmed"] = [work("B", "pubmed")]
        body = {"kind": "dataset_search", "question": "coral", "sources": ["openalex", "pubmed"]}
        response = client.post("/api/jobs", json=body)
        assert response.status_code < 300, response.get_data(as_text=True)
        jobs.drain()
        dataset_id = response.get_json()["dataset"]["id"]
        assert found_in(dataset_papers(client, dataset_id)) == {"A": ["openalex"], "B": ["pubmed"]}


class TestRuns:
    def test_a_run_shows_every_source_across_its_datasets(self, client):
        paper_id = db.get_or_create_paper(work("A", doi="https://doi.org/10.1/a"))
        other = db.get_or_create_paper(work("B"))
        first = db.create_dataset("t1", ["q"], name="One")
        second = db.create_dataset("t2", ["q"], name="Two")
        db.add_papers_to_dataset(first, [paper_id, other], sources=["openalex"])
        db.add_papers_to_dataset(second, [paper_id], sources=["pubmed"])
        run_id = db.create_analysis_run([first, second], "grade", "anthropic", "claude-haiku-4-5")
        db.record_analysis_chunk(run_id, {paper_id: {"score": 80, "rationale": "r"}, other: {"score": 10, "rationale": "r"}}, USAGE)
        results = client.get(f"/api/analysis-runs/{run_id}").get_json()["results"]
        assert found_in(results) == {"A": ["openalex", "pubmed"], "B": ["openalex"]}

    def test_a_paper_edit_does_not_send_back_an_empty_list(self, client):
        paper_id = db.get_or_create_paper(work("A"))
        dataset_id = db.create_dataset("t", ["q"], name="One")
        db.add_papers_to_dataset(dataset_id, [paper_id], sources=["openalex"])
        body = client.patch(f"/api/papers/{paper_id}", json={"title": "Paper A renamed"}).get_json()
        assert "found_in" not in body


class TestUpgrade:
    def make_version_9(self, dataset_sources):
        """Datasets with these `sources` values (raw column text) and two papers each, as a
        version 9 database had them: no rows in dataset_paper_source."""
        db.ensure_ready()
        ids = []
        for i, raw in enumerate(dataset_sources):
            dataset_id = db.create_dataset(f"topic {i}", ["q"], name=f"D{i}")
            papers = [db.get_or_create_paper(work(f"{i}x")), db.get_or_create_paper(work(f"{i}y", "pubmed"))]
            db.add_papers_to_dataset(dataset_id, papers)
            with closing(sqlite3.connect(str(db.DB_PATH))) as conn:
                conn.execute("UPDATE dataset SET sources = ? WHERE id = ?", (raw, dataset_id))
                conn.commit()
            ids.append(dataset_id)
        with closing(sqlite3.connect(str(db.DB_PATH))) as conn:
            conn.execute("DELETE FROM dataset_paper_source")
            conn.execute("PRAGMA user_version = 9")
            conn.commit()
        return ids

    def labels(self, dataset_id):
        return sorted(tuple(p["found_in"]) for p in db.get_dataset_papers(dataset_id))

    def test_single_source_datasets_are_labelled_and_multi_source_ones_are_not(self):
        single, legacy, multi = self.make_version_9(['["pubmed"]', None, '["openalex", "pubmed"]'])
        db.delete_dataset(single)  # a deleted dataset can be restored, so it is labelled too
        db._ready_for = None
        db.ensure_ready()
        assert self.labels(single) == [("pubmed",), ("pubmed",)]
        assert self.labels(legacy) == [("openalex",), ("openalex",)]  # NULL means OpenAlex
        assert self.labels(multi) == [(), ()]
        assert db.DB_PATH.with_name(f"{db.DB_PATH.name}.pre-upgrade-9-to-{db.SCHEMA_VERSION}").exists()

    def test_the_backfill_runs_only_once(self):
        (single,) = self.make_version_9(['["openalex"]'])
        db._ready_for = None
        db.ensure_ready()
        with closing(sqlite3.connect(str(db.DB_PATH))) as conn:
            conn.execute("DELETE FROM dataset_paper_source")
            conn.commit()
        db._ready_for = None
        db.ensure_ready()
        assert self.labels(single) == [(), ()]

    def test_an_older_backup_is_labelled_when_restored(self, client, tmp_path):
        (single,) = self.make_version_9(['["pubmed"]'])
        backup = tmp_path / "old.db"
        backup.write_bytes(db.DB_PATH.read_bytes())
        db._ready_for = None
        db.ensure_ready()
        with closing(sqlite3.connect(str(db.DB_PATH))) as conn:
            conn.execute("DELETE FROM dataset_paper_source")
            conn.commit()
        response = client.post("/api/data/restore", data=backup.read_bytes(), content_type="application/octet-stream")
        assert response.status_code == 200, response.get_data(as_text=True)
        assert self.labels(single) == [("pubmed",), ("pubmed",)]


class TestPurge:
    def test_purging_a_dataset_removes_its_rows_and_its_own_papers(self):
        paper_id = db.get_or_create_paper(work("A"))
        dataset_id = db.create_dataset("t", ["q"], name="One")
        db.add_papers_to_dataset(dataset_id, [paper_id], sources=["openalex"])
        db.delete_dataset(dataset_id)
        assert db.purge_from_trash("dataset", dataset_id) == 1
        with closing(db._connect()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM dataset_paper_source").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM paper").fetchone()[0] == 0
