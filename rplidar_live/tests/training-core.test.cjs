const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('../web/training-core.js');

test('score formula matches the server, including full score, overtime and floor', () => {
  for (const [seconds, expected] of [[25,100],[30,100],[33,90],[36,80],[45,50],[60,0],[90,0]]) assert.equal(core.score(seconds,30), expected);
  assert.throws(() => core.score(0,30));
  assert.throws(() => core.score(30,0));
});
test('configuration rules', () => {
  assert.deepEqual(core.config({mode:'default',groups:3,target_seconds:30}), {mode:'default',groups:3,target_seconds:30});
  assert.throws(() => core.config({mode:'default',groups:4,target_seconds:30}));
  assert.throws(() => core.config({mode:'custom',groups:0,target_seconds:30}));
  assert.throws(() => core.config({mode:'custom',groups:2.5,target_seconds:30}));
  assert.throws(() => core.config({mode:'custom',groups:2,target_seconds:0}));
  assert.equal(core.config({mode:'custom',groups:'5',target_seconds:'12.5'}).target_seconds, 12.5);
});
test('step indicator follows the automatic phase', () => {
  assert.deepEqual(core.stepState('turning').map(s => [s.current, s.done]), [[false,true],[true,false],[false,false],[false,false]]);
  assert.equal(core.stepState('wrong_direction')[0].current, true);
  assert.ok(core.stepState('armed').every(s => !s.current && !s.done));
  for (const phase of ['waiting','armed','clockwise','turning','wrong_direction','counterclockwise','finished']) assert.ok(core.PHASES[phase]);
});

test('voice cues follow each live group and deduplicate repeated progress', () => {
  const voice = core.createVoiceCues({ groups: 2, target_seconds: 12.5 });
  const round = { status: 'correct' };
  const running = (rounds_done, phase, lap_deg) => voice.update({
    status: 'running',
    progress: { rounds_done, phase, lap_deg, start: lap_deg === undefined ? undefined : {} },
    rounds: rounds_done ? [round] : [],
  });
  assert.equal(voice.opening, '本次训练共 2 组。每组先顺时针跑一圈，再逆时针跑一圈。每组目标用时 12.5 秒。第一组，开始训练。');
  assert.deepEqual(running(0, 'clockwise', 179.9), []);
  assert.deepEqual(running(0, 'clockwise', 180), ['顺时针已过半圈。']);
  assert.deepEqual(running(0, 'turning', 360), []);
  assert.deepEqual(running(0, 'counterclockwise', 180), ['逆时针已过半圈。']);
  assert.deepEqual(running(0, 'counterclockwise', 225), []);
  assert.deepEqual(running(1, 'waiting'), [`第 1 组完成，请休息 ${core.VOICE_REST_SECONDS} 秒。`]);
  assert.deepEqual(running(1, 'armed'), []);
  assert.deepEqual(running(1, 'clockwise', 12), ['第 2 组，开始。']);
  assert.deepEqual(running(1, 'clockwise', 183), ['顺时针已过半圈。']);
  assert.deepEqual(running(1, 'counterclockwise', 181), ['逆时针已过半圈。']);
  const finish = { status: 'finished', progress: { rounds_done: 2 }, rounds: [round, round] };
  assert.deepEqual(voice.update(finish), ['最后一组完成，训练结束。']);
  assert.deepEqual(voice.update(finish), []);
});

test('voice does not announce a full training completion after an early stop', () => {
  const voice = core.createVoiceCues({ groups: 1, target_seconds: 30 });
  assert.deepEqual(voice.update({
    status: 'finished', progress: { rounds_done: 1 }, rounds: [{ status: 'unfinished' }],
  }), []);
});

test('a retried group gets fresh start and half-lap cues without a completion cue', () => {
  const voice = core.createVoiceCues({ groups: 1, target_seconds: 30 });
  const next = (retries, phase, start, lap_deg) => voice.update({
    status: 'running', progress: { rounds_done: 0, retries, phase, start, lap_deg },
  });
  assert.deepEqual(next(0, 'clockwise', {}, 180), ['顺时针已过半圈。']);
  assert.deepEqual(next(1, 'retrying'), []);
  assert.deepEqual(next(1, 'armed'), []);
  assert.deepEqual(next(1, 'clockwise', {}, 20), ['第 1 组，开始。']);
  assert.deepEqual(next(1, 'clockwise', {}, 180), ['顺时针已过半圈。']);
});
