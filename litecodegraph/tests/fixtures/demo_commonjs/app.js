const direct = require('./direct');
const {run: renamed} = require('./named');
const named = require('./named');
const run = require('./named').run;
const explicitDefault = require('./combined').default;
const Widget = require('./widget');
const combined = require('./combined');

function callDirect() { direct(2); }
function callRenamed() { renamed(2); }
function callNamed() { named.run(2); }
function callProperty() { run(2); }
function callDefault() { named.default(2); }
function constructWidget() { new Widget(); }
function callCombined() { combined(2); combined.default(2); }
function callDefaultProperty() { explicitDefault(2); }
function missingDefault() { direct.default(2); }
function classNotCallable() { Widget(); }
function namespaceNotCallable() { named(2); }
