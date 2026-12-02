"""Access-probe safety with an in-memory GCS client; no external calls."""
import copy
import unittest
from unittest.mock import Mock

from release_access import validate_access


class Store:
    def __init__(self, value=None, generation='0'):
        self.value, self.generation = copy.deepcopy(value), generation
        self.writes = 0

    def read(self):
        return copy.deepcopy(self.value), self.generation

    def write(self, value, generation):
        if generation != self.generation:
            raise ValueError('Concurrent update')
        self.value = copy.deepcopy(value)
        self.generation = str(int(generation) + 1)
        self.writes += 1
        return self.generation


class AccessTests(unittest.TestCase):
    def test_existing_release_is_preserved_without_new_deployment_claim(self):
        original = {'status': 'valid', 'release': {'image_commit': 'a' * 40},
                    'updated_at_utc': '2026-11-25T00:00:00Z'}
        client = Store(original, '17')
        result = validate_access(client, Mock())
        self.assertEqual(client.value, original)
        self.assertTrue(result['preexisting_record_preserved'])
        self.assertEqual(client.writes, 2)
        self.assertFalse(result['deployment_performed'])

    def test_missing_record_gets_only_invalid_marker_without_sha(self):
        client = Store()
        result = validate_access(client, Mock())
        self.assertTrue(result['absent_record_initialized_invalid'])
        self.assertEqual(client.value['status'], 'invalid')
        self.assertNotIn('release', client.value)
        self.assertNotIn('image_commit', client.value)

    def test_isolation_failure_blocks_all_writes(self):
        client = Store()
        with self.assertRaisesRegex(ValueError, 'overbroad'):
            validate_access(client, Mock(side_effect=ValueError('overbroad identity')))
        self.assertEqual(client.writes, 0)

    def test_concurrent_modification_is_never_overwritten(self):
        client = Store()
        original_read = client.read
        count = 0
        def concurrent_read():
            nonlocal count
            count += 1
            if count == 2:
                client.value = {'status': 'invalid', 'reason': 'decommission'}
                client.generation = '99'
            return original_read()
        client.read = concurrent_read
        with self.assertRaisesRegex(ValueError, 'changed during'):
            validate_access(client, Mock())
        self.assertEqual(client.writes, 1)
        self.assertEqual(client.value['reason'], 'decommission')


if __name__ == '__main__':
    unittest.main(verbosity=2)
