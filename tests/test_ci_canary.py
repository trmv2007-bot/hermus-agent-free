"""A deliberate failure used once to prove the test job can go red."""


def test_ci_canary_the_test_job_must_fail():
    assert False, "deliberate canary: this test exists only to make the test job red"
