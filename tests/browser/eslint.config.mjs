import globals from 'globals';

export default [{
  files: ['localci/static/*.{js,mjs}'],
  languageOptions: {globals: globals.browser},
  rules: {
    'no-undef': 'error',
    'no-const-assign': 'error',
    'no-dupe-keys': 'error',
    'no-unreachable': 'error',
    'no-func-assign': 'error',
    'no-unsafe-finally': 'error',
    'no-duplicate-case': 'error',
    'valid-typeof': 'error',
  },
}];
