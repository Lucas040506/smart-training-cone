const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('../web/training-core.js');
const at = (milliseconds) => ({time_ms: 1700000000000 + milliseconds, frame_id: milliseconds, frame_index: milliseconds});
const session = (groups = 3, target = 30) => core.create({mode: 'custom', groups, target_seconds: target}, {kind: 'recording', recording_id: 'test'}, 1700000000000);
function correct(s, start, duration) {
  core.transition(s, 'start', at(start));
  core.transition(s, 'clockwise_end', at(start + duration * .4));
  core.transition(s, 'counterclockwise_start', at(start + duration * .5));
  core.transition(s, 'correct', at(start + duration));
}

test('specified scoring formula, including full score, overtime and floor', () => {
  for (const [seconds, expected] of [[25,100],[30,100],[33,90],[36,80],[45,50],[60,0],[90,0]]) assert.equal(core.score(seconds,30), expected);
  assert.throws(() => core.score(0,30));
  assert.throws(() => core.score(30,0));
});
test('counts each lap and turn, excludes inter-group rest and averages unrounded values', () => {
  const s = session(2);
  correct(s, 0, 33000);
  correct(s, 45000, 25000);
  const result = core.summarize(s);
  assert.equal(s.finished, true);
  assert.equal(result.average_score, 95);
  assert.equal(result.total_seconds, 58);
  assert.deepEqual([result.rounds[0].clockwise_seconds, result.rounds[0].turning_seconds, result.rounds[0].counterclockwise_seconds], [13.2,3.3,16.5]);
});
test('missing laps cannot be scored, backwards seeking cannot corrupt markers', () => {
  const s = session();
  core.transition(s,'start',at(1000));
  assert.throws(() => core.transition(s,'correct',at(3000)));
  assert.throws(() => core.transition(s,'clockwise_end',at(1000)));
  core.transition(s,'clockwise_end',at(2000));
  assert.throws(() => core.transition(s,'counterclockwise_start',at(1500)));
  core.transition(s,'counterclockwise_start',at(2000));
  assert.throws(() => core.transition(s,'correct',at(2000)));
  core.transition(s,'correct',at(3000));
  assert.equal(s.rounds[0].status,'correct');
});
test('incorrect, unassessed, unfinished and unstarted have no time score', () => {
  const s = session(5);
  correct(s, 0, 33000);
  core.transition(s,'start',at(40000)); core.transition(s,'incorrect',at(41000));
  core.transition(s,'start',at(42000)); core.transition(s,'unassessed',at(43000));
  core.transition(s,'start',at(44000)); core.transition(s,'finish',at(45000));
  const result=core.summarize(s);
  assert.equal(result.average_score,90);
  assert.ok(Math.abs(result.correctness-100/3)<1e-10);
  assert.equal(result.coverage,75);
  assert.equal(result.unstarted,1);
  assert.equal(result.unassessed,1);
  assert.deepEqual(result.rounds.map(r=>r.score),[90,null,null,null]);
});
test('empty session never produces a full score', () => {
  const s=session(); core.transition(s,'finish');
  assert.equal(core.summarize(s).average_score,null);
  assert.equal(core.summarize(s).correctness,null);
  assert.equal(core.summarize(s).coverage,null);
});
test('default config and invalid settings are rejected accurately', () => {
  assert.deepEqual(core.config(core.DEFAULTS),core.DEFAULTS);
  for(const [groups,target] of [[0,30],[1.5,30],[101,30],[1,0],[1,Infinity]]) assert.throws(()=>session(groups,target));
  assert.throws(()=>core.config({mode:'default',groups:2,target_seconds:30}));
});
