const math = require('../math');
const { square, square: alias, default: twice } = require('../math.js');
const double = require('../math').default;
const external = require('external');
const { square: externalSquare } = require('external');
const dynamic = require(path);

function named() { square(2); }
function renamed() { alias(2); }
function byDefault() { twice(2); }
function property() { double(2); }
function namespace() { math.square(2); math.default(2); }
function unsupported() { math(); math.hidden(); require('../math')(); }
function outside() { external.square(2); externalSquare(2); }
function nonliteral() { dynamic.square(2); }
function shadowed(math, alias) { math.square(2); alias(2); }
