"""The assertion that the batch read resolver agrees with the per-object one, shared by every app's parity cases.

``get_read_access_result`` is the reference and ``get_read_access_results`` has to return the same answer for every
object, terms included. An app that registers a batch form for its gate or its extension adds its cases to its own
tests through :func:`assert_batch_read_parity`, so the form is held to the per-object form it stands in for. Not a
test module, so pytest collects nothing from it.
"""

from epicurrents.permissions import ReadAccessTerms, get_read_access_result, get_read_access_results


def assert_batch_read_parity(user, objects, share_token=None) -> dict[str, ReadAccessTerms]:
    """Assert both resolvers decide *objects* alike for this caller, and return the batch answer.

    *objects* are instances of one model. The return value lets a case also assert what the answer is, since two
    resolvers that both grant nothing agree.
    """
    objects = list(objects)
    expected = {}
    for obj in objects:
        terms = get_read_access_result(user, obj, share_token=share_token)
        if terms.granted:
            expected[str(obj.pk)] = terms
    found = get_read_access_results(user, objects, share_token=share_token)
    assert found == expected
    return found
