def test_person_metadata() -> None:
    from sejm.parser import PersonMetadata

    p = PersonMetadata()
    assert p.get_person(1).name == "Andrzej Duda"
    assert p.get_person(1).id == 1

