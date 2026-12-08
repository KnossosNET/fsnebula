"""Tests for large debug logs sent to log/upload.

    python tests/test_log_upload.py

See tests/common.py for what is needed to run them.
"""
import unittest

from common import Base, client, models

BOUNDARY = 'logboundary'


def multipart_log(text):
    """A text part with no filename, as Knossos.NET sends the log."""
    body = ('--%s\r\nContent-Type: text/plain; charset=utf-8\r\n'
            'Content-Disposition: form-data; name=log\r\n\r\n%s\r\n--%s--\r\n'
            % (BOUNDARY, text, BOUNDARY)).encode('utf-8')
    return client.post('/api/1/log/upload', data=body,
                       content_type='multipart/form-data; boundary=%s' % BOUNDARY)


class LargeLog(Base):
    TEXT = ('x' * 99 + '\n') * 50000  # 5 MB

    def assert_stored(self, resp):
        answer = resp.get_json()
        self.assertTrue(answer['result'], answer)
        self.assertEqual(models.Log.objects(id=answer['id']).first().content, self.TEXT)

    def test_multipart_text_field(self):
        self.assert_stored(multipart_log(self.TEXT))

    def test_urlencoded_field(self):
        self.assert_stored(client.post('/api/1/log/upload', data={'log': self.TEXT}))


if __name__ == '__main__':
    unittest.main(verbosity=2)
