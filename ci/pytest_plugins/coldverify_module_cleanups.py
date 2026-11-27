import traceback
import unittest

import pytest

cleanup_failed = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    try:
        return (yield)
    finally:
        if nextitem is None or nextitem.getparent(pytest.Module) is not item.getparent(pytest.Module):
            try:
                unittest.doModuleCleanups()
            except BaseException:
                item.stash[cleanup_failed] = True
                raise


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if call.when == 'teardown' and item.stash.get(cleanup_failed, False):
        report.outcome = 'failed'
        vars(report).pop('wasxfail', None)
    return report


def pytest_sessionfinish(session):
    try:
        unittest.doModuleCleanups()
    except (Exception, pytest.fail.Exception):
        traceback.print_exc()
        session.exitstatus = 1
