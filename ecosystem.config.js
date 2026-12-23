const path = require('path');

module.exports = {
  apps: [
    {
      name: 'modem-api',
      script: path.join(__dirname, 'api_server.py'),
      interpreter: 'python',
      cwd: __dirname,
      autorestart: true,
      restart_delay: 3000,
      max_restarts: 30,
      time: true,
      env: { PYTHONUNBUFFERED: '1' },
    },
    {
      name: 'modem-proxy',
      script: path.join(__dirname, 'proxy_server.py'),
      interpreter: 'python',
      cwd: __dirname,
      autorestart: true,
      restart_delay: 3000,
      max_restarts: 30,
      time: true,
      env: { PYTHONUNBUFFERED: '1' },
    },
  ],
};
