// Flat ESLint config using the Expo preset. Run: npm run lint
const { defineConfig } = require("eslint/config");
const expoConfig = require("eslint-config-expo/flat");

module.exports = defineConfig([expoConfig, { ignores: ["dist/*", ".expo/*", "node_modules/*"] }]);
