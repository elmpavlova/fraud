import os
import pandas as pd
import shutil
from sqlalchemy import create_engine
import datetime

import psycopg2
import json

# подключение к базе данных

with open("cred.json", 'r') as f:
    cred = json.load(f)

conn = psycopg2.connect(**cred)

cursor = conn.cursor()

cursor.execute('set search_path to hmw14') 

url = f"postgresql://{cred['user']}:{cred['password']}@{cred['host']}:{cred['port']}/{cred['database']}"
engine = create_engine(url)


# функции по загрузке данных из excel файлов в стейджинговые таблицы stg
# и перемещение отработанных файлов в archive

def passport2sql(path):
    df = pd.read_excel(path)
    df.to_sql(name="stg_passport_blacklist", con=engine, schema="hmw14", if_exists="append", index=False)
    shutil.move(path, f"archive/{os.path.basename(path)}.backup")

def terminals2sql(path):
    df = pd.read_excel(path)
    df.to_sql(name="stg_terminals", con=engine, schema="hmw14", if_exists="append", index=False)
    shutil.move(path, f"archive/{os.path.basename(path)}.backup")

def transaction2sql(path):
    df = pd.read_csv(path, sep=";")
    df.to_sql(name="stg_transactions", con=engine, schema="hmw14", if_exists="append", index=False)
    shutil.move(path, f"archive/{os.path.basename(path)}.backup")


# функция по созданию таблиц из папки sql_scripts

def create_tables(path):
    with open (path, "r", encoding="utf-8") as f:
        sql_script = f.read()
    cursor.execute(sql_script)
    conn.commit()

passport2sql(r'data/passport_blacklist_03032021.xlsx')
terminals2sql(r'data/terminals_03032021.xlsx')
transaction2sql(r'data/transactions_03032021.txt')

create_tables(r'sql_scripts/create_tables.sql')


# функция по загрузке данных в таблицы фактов dwh и заполнению новыми записями из
# стейджинговых таблиц stg с учетом нормализации данных

def update_facts():
    cursor.execute("""
        insert into dwh_fact_passport_blacklist(date, passport)
        select 
            date, 
            passport 
        from stg_passport_blacklist;
""")
    
    cursor.execute(""" 
        insert into dwh_fact_transactions (
            transaction_id,
            transaction_date,
            amount,
            card_num,
            oper_type,
            oper_result,
            terminal
    )
        select
            transaction_id,
            transaction_date::timestamp,
            replace(amount, ',','.')::numeric,
            replace(card_num,' ',''),
            oper_type,
            oper_result,
            terminal
        from stg_transactions;
""")
    conn.commit()

    cursor.execute(""" 
        update dwh_dim_cards
        set card_num = replace(card_num, ' ', '')
        where card_num like '%%';
""")
    conn.commit()

update_facts()

# функция по заполнению таблицы dwh_dim_terminals
def dwh_dim_terminals():
    cursor.execute ("""
    UPDATE dwh_dim_terminals
    set 
        effective_to = current_timestamp - interval '1 second'
    where terminal_id in (select terminal_id from stg_terminals)
    and effective_to = '5999-12-31 23:59:59'::timestamp                              
""")
    cursor.execute ("""
    INSERT into dwh_dim_terminals(
        terminal_id,
        terminal_type,
        terminal_city,
        terminal_address,
        effective_from,
        effective_to,
        deleted_flg)
    select 
        terminal_id,
        terminal_type,
        terminal_city,
        terminal_address,
        current_timestamp - interval '1 second' as effective_from,
        '5999-12-31 23:59:59'::timestamp as effective_to,            
        0
    from stg_terminals                 
    on conflict (terminal_id) do nothing  
""")
    cursor.execute ("""
    UPDATE dwh_dim_terminals
    SET 
        deleted_flg = 1,
        effective_to = current_timestamp - interval '1 second'
    where terminal_id not in (select terminal_id from stg_terminals)
    and effective_to = '5999-12-31 23:59:59'::timestamp
""")
    conn.commit()

dwh_dim_terminals()

# функция по созданию таблицы с отчетом найденных мошеннических операций

def rep_fraud(conn, date):  
    load_dt = datetime.datetime.strptime(date, '%d%m%Y').date()
    with conn:
        cursor = conn.cursor()

    cursor.execute("""
            CREATE TABLE if not exists rep_fraud(
            event_dt date,
            passport varchar(32),
            fio varchar(128),
            phone varchar(128),
            event_type varchar(128),
            report_dt timestamp default current_timestamp
        );
    """)
    # удаляет все записи из БД на дату инкремента, чтобы не было дублей
    cursor.execute('''
            DELETE FROM rep_fraud
            WHERE event_dt = %s;
        ''', (load_dt,))
    
    # совершение операции при просроченном или заблокированном паспорте
    # дата транзакции > даты действия паспорта
    cursor.execute("""
        INSERT INTO rep_fraud(
            event_dt,
            passport,
            fio,
            phone,
            event_type)
        SELECT distinct on (dcl.passport_num) 
            dt.transaction_date AS event_dt,
            dcl.passport_num AS passport,
            concat(dcl.last_name, ' ', dcl.first_name, ' ', dcl.patronymic) AS fio,
            dcl.phone AS phone,
            'Просрочен паспорт' AS event_type
        FROM dwh_fact_transactions dt
        INNER JOIN dwh_dim_cards dc ON dt.card_num = dc.card_num
        INNER JOIN dwh_dim_accounts da ON dc.account = da.account
        INNER JOIN dwh_dim_clients dcl ON da.client = dcl.client_id
        WHERE dt.transaction_date::date = %s
        and dcl.passport_valid_to::date < dt.transaction_date::date
        and dcl.passport_valid_to is not NULL
        order by dcl.passport_num, dt.transaction_date desc;
""", (load_dt,)) 
    conn.commit()

    # совершение операции при недействующем договоре 
    # дата транзакции > даты действия счета
    cursor.execute("""
        INSERT INTO rep_fraud(
            event_dt,
            passport,
            fio,
            phone,
            event_type)
        SELECT distinct on (dcl.passport_num) 
            dt.transaction_date AS event_dt,
            dcl.passport_num AS passport,
            concat(dcl.last_name, ' ', dcl.first_name, ' ', dcl.patronymic) AS fio,
            dcl.phone AS phone,
            'Недействующий договор' AS event_type
        FROM dwh_fact_transactions dt
        INNER JOIN dwh_dim_cards dc ON dt.card_num = dc.card_num
        INNER JOIN dwh_dim_accounts da ON dc.account = da.account
        INNER JOIN dwh_dim_clients dcl ON da.client = dcl.client_id
        WHERE dt.transaction_date::date = %s
        and da.valid_to::date < dt.transaction_date::date
        and dcl.passport_valid_to is not NULL
        order by dcl.passport_num, dt.transaction_date desc;
""", (load_dt,)) 
    conn.commit()
    
    # совершение операции из разных городов в течение 1 часа
    cursor.execute("""
        INSERT INTO rep_fraud(
            event_dt,
            passport,
            fio,
            phone,
            event_type)
        SELECT distinct on (dcl.passport_num) 
            dt.transaction_date AS event_dt,
            dcl.passport_num AS passport,
            concat(dcl.last_name, ' ', dcl.first_name, ' ', dcl.patronymic) AS fio,
            dcl.phone AS phone,
            'Операции в разных городах в течение 1 часа' AS event_type
        FROM dwh_fact_transactions dt
        INNER JOIN dwh_dim_cards dc ON dt.card_num = dc.card_num
        INNER JOIN dwh_dim_accounts da ON dc.account = da.account
        INNER JOIN dwh_dim_clients dcl ON da.client = dcl.client_id
        INNER JOIN (
            select 
                *,
                case 
                    when terminal_city <> previous_city 
                    and (transaction_date - previous_time) <= interval '1 hour' 
                    then 'Операции в разных городах в течение 1 часа'
            end as event_type
            from (
            select 
                *,	
                lag(da.terminal_city) over (partition by da.card_num order by transaction_date) as previous_city,
                lag (da.transaction_date) over (partition by da.card_num order by transaction_date) as previous_time
            from (
            select 
                * 
            from dwh_fact_transactions dt
            inner join dwh_dim_terminals fd
            on dt.terminal = fd.terminal_id
                where cast (dt.transaction_date as date) = (select 
                cast (max(transaction_date) as date) from dwh_fact_transactions) 
                and fd.deleted_flg = 0
                and fd.effective_to > dt.transaction_date) da) dcl) tr
                on dt.transaction_id = tr.transaction_id
                where tr.event_type is not null 
                and dt.transaction_date::date = %s        
""", (load_dt,)) 
    conn.commit()

    
rep_fraud(conn, '03032021')