from agent import validate


def test_placeholder_requisition_ids_are_not_counted_as_reposts():
    assert not validate.real_requisition("See Opening ID")
    assert not validate.real_requisition("")
    assert not validate.real_requisition(None)
    assert validate.real_requisition("R448360")
    assert validate.real_requisition("7012345")
