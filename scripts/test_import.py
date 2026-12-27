import unittest
from unittest.mock import patch
from import_repositories import catalog


class CatalogTest(unittest.TestCase):
    @patch('import_repositories.request')
    def test_pagination(self, fetch):
        fetch.side_effect=[[dict(full_name=f'user/repo{i}',id=i) for i in range(100)],
                           [dict(full_name='user/last',id=100)]]
        projects=catalog('github.com','user')
        self.assertEqual(len(projects),101)
        self.assertEqual(projects[-1],('last','https://github.com/user/last.git'))
        self.assertTrue(fetch.call_args.args[0].endswith('page=2'))

    @patch('import_repositories.request')
    def test_rejects_external_clone_url(self, fetch):
        fetch.return_value=[dict(full_name='user/../../admin',id=1)]
        with self.assertRaises(ValueError):
            catalog('github.com','user')
        with self.assertRaises(ValueError):
            catalog('localhost','user')
