import unittest
from unittest.mock import Mock, patch

from requests.exceptions import Timeout

from app import app


class MessengerBotTests(unittest.TestCase):
    def setUp(self):
        app.config['TESTING'] = True
        self.client = app.test_client()

    def test_root_returns_page(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('MessengerBo', response.get_data(as_text=True))

    def test_health_route(self):
        response = self.client.get('/health')
        self.assertEqual(response.status_code, 200)
        self.assertIn('ok', response.get_json()['status'])

    def test_webhook_verification(self):
        with patch('app.VERIFY_TOKEN', 'test_verify_token'):
            response = self.client.get('/webhook?hub.mode=subscribe&hub.verify_token=test_verify_token&hub.challenge=challenge123')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(as_text=True), 'challenge123')

    def test_webhook_verification_requires_a_challenge(self):
        with patch('app.VERIFY_TOKEN', 'test_verify_token'):
            response = self.client.get('/webhook', query_string={
                'hub.mode': 'subscribe',
                'hub.verify_token': 'test_verify_token',
            })
        self.assertEqual(response.status_code, 403)

    def test_webhook_skips_invalid_events_in_a_batch(self):
        valid_event = {'sender': {'id': '123'}, 'message': {'text': 'hello'}}
        with patch('app.send_messenger_reply') as send_reply:
            response = self.client.post('/webhook', json={'entry': [
                None,
                {'messaging': {}},
                {'messaging': [None, {'sender': None, 'message': {'text': 'ignored'}}, valid_event]},
            ]})
        self.assertEqual(response.status_code, 200)
        send_reply.assert_called_once_with('123', 'Echo: hello')

    def test_webhook_ignores_outgoing_message_echoes(self):
        event = {'sender': {'id': 'page'}, 'message': {'is_echo': True, 'text': 'sent'}}
        with patch('app.send_messenger_reply') as send_reply:
            response = self.client.post('/webhook', json={'entry': [{'messaging': [event]}]})

        self.assertEqual(response.status_code, 200)
        send_reply.assert_not_called()

    def test_webhook_continues_after_a_reply_times_out(self):
        events = [
            {'sender': {'id': '123'}, 'message': {'text': 'first'}},
            {'sender': {'id': '456'}, 'message': {'text': 'second'}},
        ]
        with (
            patch('app.PAGE_ACCESS_TOKEN', 'fake-token'),
            patch('app.requests.post', side_effect=[Timeout(), Mock(status_code=200)]) as post,
        ):
            response = self.client.post('/webhook', json={'entry': [{'messaging': events}]})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs['json']['recipient'], {'id': '456'})

    def test_local_message_echo(self):
        response = self.client.post('/message', json={'text': 'hello'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['reply'], 'Echo: hello')

    def test_local_message_rejects_non_text_and_oversized_text(self):
        for payload in ({"text": ["hello"]}, {"text": True}, {"text": "x" * 4001}):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post('/message', json=payload).status_code, 400)
        self.assertEqual(self.client.post('/message', json={"text": "x" * 4000}).status_code, 200)

    def test_local_message_rejects_non_object_json(self):
        for payload in (['hello'], 'hello', 42):
            with self.subTest(payload=payload):
                response = self.client.post('/message', json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()['reply'], 'Please send a text message.')


if __name__ == '__main__':
    unittest.main()
