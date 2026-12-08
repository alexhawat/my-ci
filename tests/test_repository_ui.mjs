import test from 'node:test';
import assert from 'node:assert/strict';
import {effectiveMode, modeFlags, automationState} from '../localci/static/repository-ui.mjs';

test('repository modes round-trip, including legacy overlapping flags', () => {
  for (const mode of ['off', 'watch', 'backup', 'run']) {
    const {enabled, watch_only} = modeFlags(mode);
    assert.equal(effectiveMode({enabled, config:{watch_only, backup_workflow:mode === 'backup' ? 'ci.yml' : ''}}), mode);
    assert.equal(automationState(mode, false), 'Off');
    assert.equal(automationState(mode, true), mode === 'off' ? 'Dormant' : 'Active');
  }
  assert.equal(effectiveMode({enabled:1, config:{watch_only:true}}), 'run');
});
