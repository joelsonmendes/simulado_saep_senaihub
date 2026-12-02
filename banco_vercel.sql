begin;
create schema if not exists simulado_saep;
revoke all on schema simulado_saep from public;

create table if not exists simulado_saep.turmas (
    id bigint generated always as identity unique,
    pin text primary key,
    nome text not null,
    aberta integer not null default 1 check (aberta in (0,1))
);
create table if not exists simulado_saep.tentativas (
    token text primary key,
    pin text not null references simulado_saep.turmas(pin),
    aluno text not null,
    identidade text not null,
    respostas text,
    entrega bigint,
    unique (pin, identidade)
);
commit;
