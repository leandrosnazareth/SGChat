// Lista as contas do LibreChat em JSON (uma linha prefixada por @@JSON@@, para o script ignorar o ruído do connect).
// Executado por scripts/users.sh DENTRO do container do LibreChat:
//   docker compose exec -T -w /app/config librechat node - < scripts/lib/librechat/list-users.js
const path = require('path');
require('module-alias')({ base: path.resolve('/app', 'api') });
const mongoose = require('mongoose');
const { User } = require('@librechat/data-schemas').createModels(mongoose);
const connect = require('./connect');

(async () => {
  try {
    await connect();
    const users = await User.find({}, 'email name username role provider emailVerified createdAt').lean();
    const rows = users.map((u) => ({
      email: u.email,
      name: u.name || '',
      username: u.username || '',
      role: u.role || 'USER',
      provider: u.provider || 'local',
      emailVerified: u.emailVerified !== false,
      createdAt: u.createdAt ? new Date(u.createdAt).toISOString() : '',
    }));
    console.log('@@JSON@@' + JSON.stringify(rows));
    process.exit(0);
  } catch (err) {
    console.error('Erro ao listar usuários:', err.message);
    process.exit(1);
  }
})();
