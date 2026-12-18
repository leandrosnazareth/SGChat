// Define a senha de uma conta do LibreChat sem prompt e encerra as sessões abertas dela.
// Executado por scripts/users.sh DENTRO do container do LibreChat. O e-mail e a senha vêm por variáveis de
// ambiente (SG_EMAIL, SG_PASSWORD), nunca por argumento (não aparecem na lista de processos).
//   docker compose exec -T -w /app/config -e SG_EMAIL=... -e SG_PASSWORD=... librechat node - < set-password.js
// Uso para "desativar": a senha é um valor aleatório que ninguém conhece (SG_PASSWORD gerado pelo script).
const path = require('path');
require('module-alias')({ base: path.resolve('/app', 'api') });
const bcrypt = require('bcryptjs');
const mongoose = require('mongoose');
const { User, Session } = require('@librechat/data-schemas').createModels(mongoose);
const connect = require('./connect');

(async () => {
  const email = (process.env.SG_EMAIL || '').trim().toLowerCase();
  const password = process.env.SG_PASSWORD || '';
  if (!email || password.length < 8) {
    console.error('Informe SG_EMAIL e SG_PASSWORD (mínimo de 8 caracteres).');
    process.exit(2);
  }
  try {
    await connect();
    const user = await User.findOne({ email });
    if (!user) {
      console.error('Usuário não encontrado: ' + email);
      process.exit(3);
    }
    const hash = await bcrypt.hash(password, await bcrypt.genSalt(10));
    await User.updateOne({ _id: user._id }, { password: hash, passwordVersion: Date.now() });
    // Sessões abertas (refresh tokens) deixam de valer: o usuário precisa entrar de novo.
    const removed = await Session.deleteMany({ user: user._id });
    console.log('@@OK@@ senha definida; sessões encerradas: ' + (removed.deletedCount || 0));
    process.exit(0);
  } catch (err) {
    console.error('Erro ao definir a senha:', err.message);
    process.exit(1);
  }
})();
