"""Amethyst JSON-RPC transport and job polling."""

import json
import logging
import os
import selectors
import subprocess
import threading
import time

LOG = logging.getLogger("constellation")


class RPC:
    def __init__(self, command, timeout=60, job_timeout=900):
        self.command = command
        self.timeout, self.job_timeout = timeout, job_timeout
        self.sequence = 0
        self.proc = None
        self.buffer = b''
        self.active_job = None

    def __enter__(self):
        self.proc = subprocess.Popen(self.command + ['headless', '--stdio'],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.stderr_thread = threading.Thread(
            target=self._read_stderr, daemon=True)
        self.stderr_thread.start()
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.proc.stdout, selectors.EVENT_READ)
        return self

    def _read_stderr(self):
        for line in self.proc.stderr:
            LOG.debug("Amethyst: %s", line.decode(
                "utf-8", errors="replace").rstrip())

    def __exit__(self, typ, val, tb):
        if self.active_job:
            LOG.warning(
                'RPC job may be unfinished. Inspect Amethyst job history before retrying: %s', self.active_job)
        self.selector.close()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            # Do not silently kill a service with a potentially active mutation.
            LOG.warning(
                'Amethyst RPC service did not exit promptly; PID %s', self.proc.pid)
        self.proc.stdout.close()
        if self.proc.poll() is not None:
            self.stderr_thread.join(timeout=2)
            self.proc.stderr.close()

    def call(self, method, params=None):
        self.sequence += 1
        LOG.debug('RPC request: %s', method)
        req = {'jsonrpc': '2.0', 'id': self.sequence,
               'method': method, 'params': params or {}}
        self.proc.stdin.write((json.dumps(req)+'\n').encode())
        self.proc.stdin.flush()
        deadline = time.monotonic() + self.timeout
        while b'\n' not in self.buffer:
            left = deadline-time.monotonic()
            if left <= 0 or not self.selector.select(left):
                raise ValueError(
                    f'RPC timeout: {method}; do not blindly retry a mutation')
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise ValueError(f'RPC service disconnected: {method}')
            self.buffer += chunk
            if len(self.buffer) > 64*1024*1024:
                raise ValueError('RPC response exceeds 64 MiB')
        line, self.buffer = self.buffer.split(b'\n', 1)
        res = json.loads(line)
        if res.get('jsonrpc') != '2.0' or res.get('id') != self.sequence:
            raise ValueError(f'Unexpected RPC response to {method}')
        if 'error' in res:
            raise ValueError(
                f'{method}: {json.dumps(res["error"], ensure_ascii=False)}')
        return res['result']

    def job(self, method, params):
        LOG.debug('RPC job: %s', method)
        labels = {
            'restore.start': 'Restoring current deployment...',
            'downloads.install.start': 'Importing Constellation...',
            'mods.set_enabled.start': 'Activating mod...',
            'plugins.set_enabled.start': 'Activating plugin...',
            'deploy.start': 'Deploying profile...'
        }
        if method == 'mods.remove.start':
            LOG.info('Removing Constellation through Amethyst...')
        elif method in ('mods.set_enabled.start', 'plugins.set_enabled.start') and all(
            not change['enabled'] for change in params['changes']
        ):
            LOG.info('Deactivating mod...' if method.startswith(
                'mods.') else 'Deactivating plugin...')
        elif method in labels:
            LOG.info(labels[method])
        job = self.call(method, params)['job']
        self.active_job = job['id']
        deadline = time.monotonic()+self.job_timeout
        while True:
            state = job['state']
            if state == 'succeeded':
                self.active_job = None
                return job.get('result') or {}
            if state in ('failed', 'cancelled', 'interrupted'):
                self.active_job = None
                LOG.debug('Failed RPC job: %s', json.dumps(
                    job, ensure_ascii=False))
                try:
                    events = self.call(
                        'jobs.events', {'job_id': job['id'], 'after': 0, 'wait_ms': 0})
                    LOG.debug('Failed RPC job events: %s',
                              json.dumps(events, ensure_ascii=False))
                except (ValueError, OSError, KeyError) as exc:
                    LOG.debug('Could not read job events: %s', exc)
                hint = ' Close Amethyst completely and inspect its job history before retrying.' if method == 'restore.start' else ''
                raise ValueError(
                    f'{method}: {state}: {job.get("error")}{hint}')
            if state == 'waiting_for_input' or time.monotonic() >= deadline:
                if job.get('cancellable'):
                    self.call('jobs.cancel', {'job_id': job['id']})
                raise ValueError(
                    f'{method}: {state} or timeout; inspect job {job["id"]} in Amethyst')
            if state not in ('queued', 'running'):
                raise ValueError(f'Unexpected job state {state}')
            time.sleep(.35)
            job = self.call('jobs.get', {'job_id': job['id']})['job']
