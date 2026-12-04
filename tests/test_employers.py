"""Who is the same employer, and the round-by-round order that spreads a ranked list across employers."""

from __future__ import annotations

from types import SimpleNamespace

from jobhunt.employers import EmployerCounts, same_employer, spread


def test_a_group_and_its_divisions_are_one_employer():
    assert same_employer("Exemple", "EXEMPLE SAS")
    assert same_employer("Exemple", "Exemple Défense et Espace")
    assert same_employer("Groupe Exemple", "Exemple Ingénierie France")
    assert same_employer("ABC", "A.B.C. Commissariat aux essais")
    assert not same_employer("Exemple Nord", "Exemple Sud")  # two divisions never named after one another
    assert not same_employer("Usines Exemple", "Exemple")  # the shared word does not open the longer name
    assert not same_employer("Exemple", "Autre")
    assert not same_employer(None, None) and not same_employer("", "Exemple")  # no name: nobody's sibling


def test_counts_add_up_an_employer_with_its_group_and_divisions():
    counts = EmployerCounts(["Exemple", "Exemple Défense", "Exemple Défense", "Autre", None])
    assert counts.count("Exemple") == 3
    assert counts.count("Exemple Défense") == 3  # its own two and the group's one
    assert counts.count("Exemple Espace") == 1  # the group's one only
    assert counts.count("Autre SAS") == 1 and counts.count("Inconnue") == 0 and counts.count(None) == 0


def posting(company, rank):
    return SimpleNamespace(company=company, rank=rank)


def test_spread_gives_every_employer_a_turn_before_any_second_one():
    ranked = [posting("Grande", 95), posting("Grande", 94), posting("Grande Filiale", 93), posting("Petite", 70),
              posting(None, 60), posting("Autre", 50), posting(None, 40)]
    kept, held = spread(ranked, lambda job: 0)
    assert [(job.company, job.rank) for job in kept] == [
        ("Grande", 95), ("Petite", 70), (None, 60), ("Autre", 50), (None, 40),  # first turns, best first
        ("Grande", 94), ("Grande Filiale", 93)]  # then the employer's second and third postings
    assert held == []


def test_spread_counts_what_the_employer_already_has_and_holds_those_at_the_cap():
    ranked = [posting("Servie", 99), posting("Entamée", 90), posting("Neuve", 60), posting("Entamée", 55)]
    already = {"Servie": 3, "Entamée": 1, "Neuve": 0}
    kept, held = spread(ranked, lambda job: already[job.company], cap=3)
    assert [(job.company, job.rank) for job in kept] == [("Neuve", 60), ("Entamée", 90), ("Entamée", 55)]
    assert [(job.company, job.rank) for job in held] == [("Servie", 99)]
