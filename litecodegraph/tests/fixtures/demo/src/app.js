const { formatTokens } = require('../lib/utils');

function runPipeline(text) {
    return formatTokens(text);
}

module.exports = { runPipeline };
