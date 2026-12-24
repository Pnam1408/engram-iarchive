from engram.client.coordination import ClientObjectLockManager


def test_lock_manager_returns_same_lock_for_same_object():
    manager = ClientObjectLockManager()
    assert manager.lock_for("obj") is manager.lock_for("obj")


def test_lock_manager_returns_different_locks_for_different_objects():
    manager = ClientObjectLockManager()
    assert manager.lock_for("obj-a") is not manager.lock_for("obj-b")
