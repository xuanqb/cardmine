import js from "@eslint/js";
import globals from "globals";

const sharedLanguageOptions = {
  ecmaVersion: 2022,
  globals: {
    ...globals.browser,
    CodeMirror: "readonly",
    DOMPurify: "readonly",
    hljs: "readonly",
    markdownit: "readonly",
  },
};

const sharedRules = {
  ...js.configs.recommended.rules,
  eqeqeq: ["error", "always", { null: "ignore" }],
  "no-redeclare": "error",
  "no-restricted-globals": [
    "error",
    { name: "alert", message: "请使用页面提示或 .modal 代替 alert" },
    { name: "prompt", message: "请使用 .modal 表单代替 prompt" },
  ],
  "no-restricted-properties": [
    "error",
    {
      object: "window",
      property: "alert",
      message: "请使用页面提示或 .modal 代替 window.alert",
    },
    {
      object: "window",
      property: "prompt",
      message: "请使用 .modal 表单代替 window.prompt",
    },
    {
      object: "globalThis",
      property: "alert",
      message: "请使用页面提示或 .modal 代替 alert",
    },
    {
      object: "globalThis",
      property: "prompt",
      message: "请使用 .modal 表单代替 prompt",
    },
  ],
  "no-shadow": "warn",
  "no-unused-vars": [
    "error",
    {
      args: "after-used",
      argsIgnorePattern: "^_",
      caughtErrors: "none",
      varsIgnorePattern: "^_",
    },
  ],
};

export default [
  {
    ignores: ["app/web/vendor/**"],
  },
  {
    files: ["app/web/*.js"],
    ignores: ["app/web/card.js"],
    ...js.configs.recommended,
    languageOptions: {
      ...sharedLanguageOptions,
      sourceType: "script",
    },
    rules: sharedRules,
  },
  {
    files: ["app/web/card.js", "app/web/card/*.js"],
    ...js.configs.recommended,
    languageOptions: {
      ...sharedLanguageOptions,
      sourceType: "module",
    },
    rules: sharedRules,
  },
];
