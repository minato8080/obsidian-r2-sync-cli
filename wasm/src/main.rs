use aes::cipher::{generic_array::GenericArray, BlockDecrypt, BlockEncrypt, KeyInit};
use aes::Aes256;
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use poly1305::Poly1305;
use salsa20::cipher::{KeyIvInit, StreamCipher};
use salsa20::XSalsa20;
use std::fmt;
use std::io::{self, Read, Write};
use std::time::Instant;

const PROTOCOL_MAGIC: &[u8; 4] = b"R2C1";
const PROTOCOL_VERSION: u8 = 1;
const REQUEST_HEADER_SIZE: usize = 110;
const MAX_SERVER_REQUEST_SIZE: usize = 128 * 1024 * 1024;
const MAX_BATCH_INPUT_SIZE: usize = MAX_SERVER_REQUEST_SIZE + REQUEST_HEADER_SIZE + 4;

const OP_CONTENT_ENCRYPT: u8 = 1;
const OP_CONTENT_DECRYPT: u8 = 2;
const OP_PATH_ENCRYPT: u8 = 3;
const OP_PATH_DECRYPT: u8 = 4;

const FILE_MAGIC: &[u8; 8] = b"RCLONE\0\0";
const FILE_HEADER_SIZE: usize = 32;
const BLOCK_DATA_SIZE: usize = 64 * 1024;
const BLOCK_TAG_SIZE: usize = 16;
const BLOCK_SIZE: usize = BLOCK_DATA_SIZE + BLOCK_TAG_SIZE;

#[derive(Debug)]
enum Error {
    InvalidRequest(&'static str),
    InvalidInput(&'static str),
    InvalidUtf8,
    AuthenticationFailed,
    Io(io::Error),
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidRequest(message) => write!(formatter, "invalid request: {message}"),
            Self::InvalidInput(message) => write!(formatter, "invalid input: {message}"),
            Self::InvalidUtf8 => formatter.write_str("invalid UTF-8"),
            Self::AuthenticationFailed => {
                formatter.write_str("encrypted block authentication failed")
            }
            Self::Io(error) => write!(formatter, "I/O error: {error}"),
        }
    }
}

impl From<io::Error> for Error {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

type Result<T> = std::result::Result<T, Error>;

struct Request<'a> {
    operation: u8,
    data_key: [u8; 32],
    name_key: [u8; 32],
    name_tweak: [u8; 16],
    nonce: [u8; 24],
    payload: &'a [u8],
}

fn parse_request(input: &[u8]) -> Result<Request<'_>> {
    if input.len() < REQUEST_HEADER_SIZE {
        return Err(Error::InvalidRequest("header is truncated"));
    }
    if &input[0..4] != PROTOCOL_MAGIC {
        return Err(Error::InvalidRequest("bad protocol magic"));
    }
    if input[4] != PROTOCOL_VERSION {
        return Err(Error::InvalidRequest("unsupported protocol version"));
    }
    let operation = input[5];
    if !(OP_CONTENT_ENCRYPT..=OP_PATH_DECRYPT).contains(&operation) {
        return Err(Error::InvalidRequest("unknown operation"));
    }

    let mut data_key = [0u8; 32];
    data_key.copy_from_slice(&input[6..38]);
    let mut name_key = [0u8; 32];
    name_key.copy_from_slice(&input[38..70]);
    let mut name_tweak = [0u8; 16];
    name_tweak.copy_from_slice(&input[70..86]);
    let mut nonce = [0u8; 24];
    nonce.copy_from_slice(&input[86..110]);

    Ok(Request {
        operation,
        data_key,
        name_key,
        name_tweak,
        nonce,
        payload: &input[REQUEST_HEADER_SIZE..],
    })
}

fn aes_block(input: &[u8; 16], key: &[u8; 32], decrypt: bool) -> [u8; 16] {
    let cipher = Aes256::new(GenericArray::from_slice(key));
    let mut block = GenericArray::clone_from_slice(input);
    if decrypt {
        cipher.decrypt_block(&mut block);
    } else {
        cipher.encrypt_block(&mut block);
    }
    let mut output = [0u8; 16];
    output.copy_from_slice(&block);
    output
}

fn xor_block(left: &[u8; 16], right: &[u8; 16]) -> [u8; 16] {
    let mut output = [0u8; 16];
    for index in 0..16 {
        output[index] = left[index] ^ right[index];
    }
    output
}

fn double_block(value: &[u8; 16]) -> [u8; 16] {
    let mut output = [0u8; 16];
    let mut carry = 0u8;
    for index in 0..16 {
        let current = value[index];
        output[index] = (current << 1) | carry;
        carry = current >> 7;
    }
    if carry != 0 {
        output[0] ^= 0x87;
    }
    output
}

fn eme_transform(data: &[u8], tweak: &[u8; 16], key: &[u8; 32], decrypt: bool) -> Result<Vec<u8>> {
    if data.is_empty() || data.len() % 16 != 0 {
        return Err(Error::InvalidInput(
            "EME input must be non-empty and block aligned",
        ));
    }

    let mut l_table = Vec::with_capacity(data.len() / 16);
    let zero = [0u8; 16];
    let mut current = double_block(&aes_block(&zero, key, false));
    for _ in data.chunks_exact(16) {
        l_table.push(current);
        current = double_block(&current);
    }

    let mut transformed = Vec::with_capacity(l_table.len());
    for (block, l_value) in data.chunks_exact(16).zip(l_table.iter()) {
        let mut block_array = [0u8; 16];
        block_array.copy_from_slice(block);
        transformed.push(aes_block(&xor_block(&block_array, l_value), key, decrypt));
    }

    let mut mp = *tweak;
    for block in &transformed {
        for index in 0..16 {
            mp[index] ^= block[index];
        }
    }
    let mc = aes_block(&mp, key, decrypt);
    let mut mask = xor_block(&mp, &mc);
    for block in transformed.iter_mut().skip(1) {
        mask = double_block(&mask);
        for index in 0..16 {
            block[index] ^= mask[index];
        }
    }

    let mut first = mc;
    for index in 0..16 {
        first[index] ^= tweak[index];
    }
    for block in transformed.iter().skip(1) {
        for index in 0..16 {
            first[index] ^= block[index];
        }
    }
    transformed[0] = first;

    let mut output = Vec::with_capacity(data.len());
    for (block, l_value) in transformed.iter().zip(l_table.iter()) {
        let transformed_block = aes_block(block, key, decrypt);
        for index in 0..16 {
            output.push(transformed_block[index] ^ l_value[index]);
        }
    }
    Ok(output)
}

fn pad_pkcs7(input: &[u8]) -> Vec<u8> {
    let padding = 16 - (input.len() % 16);
    let mut output = Vec::with_capacity(input.len() + padding);
    output.extend_from_slice(input);
    output.extend(std::iter::repeat(padding as u8).take(padding));
    output
}

fn unpad_pkcs7(input: &[u8]) -> Result<&[u8]> {
    if input.is_empty() || input.len() % 16 != 0 {
        return Err(Error::InvalidInput("invalid PKCS#7 input"));
    }
    let padding = *input.last().unwrap() as usize;
    if !(1..=16).contains(&padding)
        || input[input.len() - padding..]
            .iter()
            .any(|&value| value as usize != padding)
    {
        return Err(Error::InvalidInput("invalid PKCS#7 padding"));
    }
    Ok(&input[..input.len() - padding])
}

fn encrypt_path(input: &[u8], key: &[u8; 32], tweak: &[u8; 16]) -> Result<Vec<u8>> {
    let path = std::str::from_utf8(input).map_err(|_| Error::InvalidUtf8)?;
    let mut segments = Vec::new();
    for segment in path.split('/') {
        if segment.is_empty() {
            segments.push(String::new());
            continue;
        }
        let padded = pad_pkcs7(segment.as_bytes());
        let encrypted = eme_transform(&padded, tweak, key, false)?;
        segments.push(URL_SAFE_NO_PAD.encode(encrypted));
    }
    Ok(segments.join("/").into_bytes())
}

fn decrypt_path(input: &[u8], key: &[u8; 32], tweak: &[u8; 16]) -> Result<Vec<u8>> {
    let path = std::str::from_utf8(input).map_err(|_| Error::InvalidUtf8)?;
    let mut segments = Vec::new();
    for segment in path.split('/') {
        if segment.is_empty() {
            segments.push(String::new());
            continue;
        }
        let encrypted = URL_SAFE_NO_PAD
            .decode(segment)
            .map_err(|_| Error::InvalidInput("invalid Base64 path segment"))?;
        let padded = eme_transform(&encrypted, tweak, key, true)?;
        let plaintext = unpad_pkcs7(&padded)?;
        let segment = std::str::from_utf8(plaintext).map_err(|_| Error::InvalidUtf8)?;
        segments.push(segment.to_owned());
    }
    Ok(segments.join("/").into_bytes())
}

fn increment_nonce(nonce: &mut [u8; 24]) {
    for digit in nonce.iter_mut() {
        let old = *digit;
        *digit = old.wrapping_add(1);
        if *digit != 0 {
            break;
        }
    }
}

fn xsalsa_stream(key: &[u8; 32], nonce: &[u8; 24], length: usize) -> Vec<u8> {
    let mut stream = vec![0u8; length];
    let mut cipher = XSalsa20::new(
        GenericArray::from_slice(key),
        GenericArray::from_slice(nonce),
    );
    cipher.apply_keystream(&mut stream);
    stream
}

fn poly1305_tag(ciphertext: &[u8], key: &[u8]) -> [u8; 16] {
    let mac = <Poly1305 as poly1305::universal_hash::KeyInit>::new(GenericArray::from_slice(key));
    let digest = mac.compute_unpadded(ciphertext);
    let mut tag = [0u8; 16];
    tag.copy_from_slice(&digest);
    tag
}

fn equal_bytes(left: &[u8], right: &[u8]) -> bool {
    if left.len() != right.len() {
        return false;
    }
    let mut difference = 0u8;
    for (left, right) in left.iter().zip(right.iter()) {
        difference |= left ^ right;
    }
    difference == 0
}

fn secretbox_encrypt(plaintext: &[u8], key: &[u8; 32], nonce: &[u8; 24]) -> Vec<u8> {
    let stream = xsalsa_stream(key, nonce, plaintext.len() + 32);
    let mut ciphertext = Vec::with_capacity(plaintext.len());
    for (plain, mask) in plaintext.iter().zip(stream[32..].iter()) {
        ciphertext.push(plain ^ mask);
    }
    let tag = poly1305_tag(&ciphertext, &stream[..32]);
    let mut output = Vec::with_capacity(BLOCK_TAG_SIZE + ciphertext.len());
    output.extend_from_slice(&tag);
    output.extend_from_slice(&ciphertext);
    output
}

fn secretbox_decrypt(encrypted: &[u8], key: &[u8; 32], nonce: &[u8; 24]) -> Result<Vec<u8>> {
    if encrypted.len() <= BLOCK_TAG_SIZE {
        return Err(Error::InvalidInput("encrypted block is too short"));
    }
    let tag = &encrypted[..BLOCK_TAG_SIZE];
    let ciphertext = &encrypted[BLOCK_TAG_SIZE..];
    let stream = xsalsa_stream(key, nonce, ciphertext.len() + 32);
    let expected = poly1305_tag(ciphertext, &stream[..32]);
    if !equal_bytes(tag, &expected) {
        return Err(Error::AuthenticationFailed);
    }
    let mut output = Vec::with_capacity(ciphertext.len());
    for (encrypted, mask) in ciphertext.iter().zip(stream[32..].iter()) {
        output.push(encrypted ^ mask);
    }
    Ok(output)
}

fn encrypt_content(plaintext: &[u8], key: &[u8; 32], first_nonce: &[u8; 24]) -> Vec<u8> {
    let mut output = Vec::with_capacity(FILE_HEADER_SIZE + plaintext.len() + BLOCK_TAG_SIZE);
    output.extend_from_slice(FILE_MAGIC);
    output.extend_from_slice(first_nonce);
    let mut nonce = *first_nonce;
    for block in plaintext.chunks(BLOCK_DATA_SIZE) {
        output.extend_from_slice(&secretbox_encrypt(block, key, &nonce));
        increment_nonce(&mut nonce);
    }
    output
}

fn decrypt_content(encrypted: &[u8], key: &[u8; 32]) -> Result<Vec<u8>> {
    if encrypted.len() < FILE_HEADER_SIZE {
        return Err(Error::InvalidInput("encrypted file is too short"));
    }
    if &encrypted[..FILE_MAGIC.len()] != FILE_MAGIC {
        return Err(Error::InvalidInput("not an rclone encrypted file"));
    }
    let mut nonce = [0u8; 24];
    nonce.copy_from_slice(&encrypted[FILE_MAGIC.len()..FILE_HEADER_SIZE]);
    let payload = &encrypted[FILE_HEADER_SIZE..];
    let mut output = Vec::new();
    let mut offset = 0;
    while offset < payload.len() {
        let block_size = std::cmp::min(BLOCK_SIZE, payload.len() - offset);
        if block_size <= BLOCK_TAG_SIZE {
            return Err(Error::InvalidInput("truncated encrypted block"));
        }
        output.extend_from_slice(&secretbox_decrypt(
            &payload[offset..offset + block_size],
            key,
            &nonce,
        )?);
        offset += block_size;
        increment_nonce(&mut nonce);
    }
    Ok(output)
}

fn process(request: Request<'_>) -> Result<Vec<u8>> {
    match request.operation {
        OP_CONTENT_ENCRYPT => Ok(encrypt_content(
            &request.payload,
            &request.data_key,
            &request.nonce,
        )),
        OP_CONTENT_DECRYPT => decrypt_content(request.payload, &request.data_key),
        OP_PATH_ENCRYPT => encrypt_path(&request.payload, &request.name_key, &request.name_tweak),
        OP_PATH_DECRYPT => decrypt_path(&request.payload, &request.name_key, &request.name_tweak),
        _ => Err(Error::InvalidRequest("unknown operation")),
    }
}

fn run() -> Result<()> {
    let mut input = Vec::new();
    io::stdin().read_to_end(&mut input)?;
    let request = parse_request(&input)?;
    let output = process(request)?;
    io::stdout().write_all(&output)?;
    io::stdout().flush()?;
    Ok(())
}

fn write_server_response<W: Write>(writer: &mut W, result: Result<Vec<u8>>) -> Result<()> {
    let response = response_bytes(result)?;
    let length = u32::try_from(response.len())
        .map_err(|_| Error::InvalidInput("server response is too large"))?;
    writer.write_all(&length.to_le_bytes())?;
    writer.write_all(&response)?;
    writer.flush()?;
    Ok(())
}

fn response_bytes(result: Result<Vec<u8>>) -> Result<Vec<u8>> {
    let mut response = Vec::new();
    match result {
        Ok(output) => {
            response.push(0);
            response.extend_from_slice(&output);
        }
        Err(error) => {
            response.push(1);
            response.extend_from_slice(error.to_string().as_bytes());
        }
    }
    Ok(response)
}

fn run_server() -> Result<()> {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = stdin.lock();
    let mut writer = stdout.lock();
    loop {
        let mut length_bytes = [0u8; 4];
        match reader.read_exact(&mut length_bytes) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => break,
            Err(error) => return Err(error.into()),
        }
        let length = u32::from_le_bytes(length_bytes) as usize;
        if length > MAX_SERVER_REQUEST_SIZE {
            return Err(Error::InvalidRequest("server request is too large"));
        }
        let mut input = vec![0u8; length];
        if let Err(error) = reader.read_exact(&mut input) {
            if error.kind() == io::ErrorKind::UnexpectedEof {
                return Err(Error::InvalidRequest("server request is truncated"));
            }
            return Err(error.into());
        }
        let result = parse_request(&input).and_then(process);
        write_server_response(&mut writer, result)?;
    }
    Ok(())
}

fn process_batch_input(input: &[u8]) -> Result<Vec<u8>> {
    if input.len() > MAX_BATCH_INPUT_SIZE {
        return Err(Error::InvalidRequest("batch input is too large"));
    }
    let mut output = Vec::new();
    let mut offset = 0usize;
    while offset < input.len() {
        if input.len() - offset < 4 {
            return Err(Error::InvalidRequest("batch frame length is truncated"));
        }
        let length = u32::from_le_bytes(
            input[offset..offset + 4]
                .try_into()
                .map_err(|_| Error::InvalidRequest("batch frame length is invalid"))?,
        ) as usize;
        offset += 4;
        if length > MAX_SERVER_REQUEST_SIZE {
            return Err(Error::InvalidRequest("batch request is too large"));
        }
        if input.len() - offset < length {
            return Err(Error::InvalidRequest("batch request is truncated"));
        }
        let result = parse_request(&input[offset..offset + length]).and_then(process);
        offset += length;
        let response = response_bytes(result)?;
        let response_length = u32::try_from(response.len())
            .map_err(|_| Error::InvalidInput("batch response is too large"))?;
        output.extend_from_slice(&response_length.to_le_bytes());
        output.extend_from_slice(&response);
    }
    Ok(output)
}

fn run_batch() -> Result<()> {
    let mut input = Vec::new();
    io::stdin().read_to_end(&mut input)?;
    let output = process_batch_input(&input)?;
    io::stdout().write_all(&output)?;
    io::stdout().flush()?;
    Ok(())
}

fn hex_digit(value: u8) -> Option<u8> {
    match value {
        b'0'..=b'9' => Some(value - b'0'),
        b'a'..=b'f' => Some(value - b'a' + 10),
        b'A'..=b'F' => Some(value - b'A' + 10),
        _ => None,
    }
}

fn decode_hex(value: &str) -> Result<Vec<u8>> {
    let bytes = value.as_bytes();
    if bytes.len() % 2 != 0 {
        return Err(Error::InvalidInput("self-test hex is not byte aligned"));
    }
    let mut output = Vec::with_capacity(bytes.len() / 2);
    for pair in bytes.chunks_exact(2) {
        let high = hex_digit(pair[0]).ok_or(Error::InvalidInput(
            "self-test hex contains an invalid digit",
        ))?;
        let low = hex_digit(pair[1]).ok_or(Error::InvalidInput(
            "self-test hex contains an invalid digit",
        ))?;
        output.push((high << 4) | low);
    }
    Ok(output)
}

fn run_self_test() -> Result<()> {
    let data_key: [u8; 32] =
        decode_hex("498f2c63fff5e474c8deabfa2d091d967f4f96cab439667709c3a2cfca174aad")?
            .try_into()
            .map_err(|_| Error::InvalidInput("self-test data key has the wrong size"))?;
    let encrypted_content = decode_hex(concat!(
        "52434c4f4e450000000102030405060708090a0b0c0d0e0f1011121314151617",
        "1d840608f1e4c1ee2dc861e09e08b19eca3219482673c21456f82d579c4e62e60c6f",
        "452aff0b",
    ))?;
    let expected_plain = decode_hex("e697a5e69cace8aa9ee381ae4d61726b646f776e5c6e")?;
    if decrypt_content(&encrypted_content, &data_key)? != expected_plain {
        return Err(Error::InvalidInput("content compatibility vector mismatch"));
    }
    println!("content compatibility vector: OK");

    let name_key: [u8; 32] =
        decode_hex("5651b7e141ff23491c5f1b6f9dd4163839380393d0643a052b39ad61e4f85d23")?
            .try_into()
            .map_err(|_| Error::InvalidInput("self-test name key has the wrong size"))?;
    let name_tweak: [u8; 16] = decode_hex("d9bf72eea6b6ed0b593bfd3e170afd35")?
        .try_into()
        .map_err(|_| Error::InvalidInput("self-test name tweak has the wrong size"))?;
    let plain_path = "深い階層/note 日本語.md".as_bytes();
    let expected_path = b"-onHdzFTWqw_CLt0KW16rw/GcYc3DaSITf6jaTJoLooEyruftqJY7KDGYnUwQy3MrA";
    let encrypted_path = encrypt_path(plain_path, &name_key, &name_tweak)?;
    if encrypted_path != expected_path {
        return Err(Error::InvalidInput("path compatibility vector mismatch"));
    }
    if decrypt_path(&encrypted_path, &name_key, &name_tweak)? != plain_path {
        return Err(Error::InvalidInput("path roundtrip mismatch"));
    }
    println!("path compatibility vector: OK");

    let protocol_data_key = [0u8; 32];
    let protocol_name_key = [0x23u8; 32];
    let protocol_tweak = [0x11u8; 16];
    let protocol_nonce = [0u8; 24];
    let mut protocol_request = Vec::with_capacity(REQUEST_HEADER_SIZE + plain_path.len());
    protocol_request.extend_from_slice(PROTOCOL_MAGIC);
    protocol_request.push(PROTOCOL_VERSION);
    protocol_request.push(OP_PATH_ENCRYPT);
    protocol_request.extend_from_slice(&protocol_data_key);
    protocol_request.extend_from_slice(&protocol_name_key);
    protocol_request.extend_from_slice(&protocol_tweak);
    protocol_request.extend_from_slice(&protocol_nonce);
    let protocol_plain = "nested/日本語.md".as_bytes();
    protocol_request.extend_from_slice(protocol_plain);
    let protocol_encrypted = process(parse_request(&protocol_request)?)?;
    let protocol_decrypted_request = {
        let mut request = protocol_request[..REQUEST_HEADER_SIZE].to_vec();
        request[5] = OP_PATH_DECRYPT;
        request.extend_from_slice(&protocol_encrypted);
        request
    };
    if process(parse_request(&protocol_decrypted_request)?)? != protocol_plain {
        return Err(Error::InvalidInput("protocol path roundtrip mismatch"));
    }
    println!("protocol path roundtrip: OK");

    let roundtrip_key = [0x42u8; 32];
    let roundtrip_nonce = [0x17u8; 24];
    let roundtrip_plaintext = (0..(BLOCK_DATA_SIZE + 1234))
        .map(|value| (value % 251) as u8)
        .collect::<Vec<_>>();
    let roundtrip_encrypted =
        encrypt_content(&roundtrip_plaintext, &roundtrip_key, &roundtrip_nonce);
    if decrypt_content(&roundtrip_encrypted, &roundtrip_key)? != roundtrip_plaintext {
        return Err(Error::InvalidInput(
            "multi-block content roundtrip mismatch",
        ));
    }
    println!("multi-block content roundtrip: OK");

    let mut tampered = encrypt_content(b"authenticated", &roundtrip_key, &roundtrip_nonce);
    *tampered
        .last_mut()
        .ok_or(Error::InvalidInput("self-test tamper input is empty"))? ^= 1;
    if !matches!(
        decrypt_content(&tampered, &roundtrip_key),
        Err(Error::AuthenticationFailed)
    ) {
        return Err(Error::InvalidInput(
            "authentication failure was not detected",
        ));
    }
    println!("authentication failure detection: OK");
    println!("r2crypt.wasm self-test: PASS");
    Ok(())
}

struct BenchmarkOptions {
    files: usize,
    bytes_per_file: usize,
    repeats: usize,
    warmups: usize,
}

impl Default for BenchmarkOptions {
    fn default() -> Self {
        Self {
            files: 256,
            bytes_per_file: 16 * 1024,
            repeats: 5,
            warmups: 1,
        }
    }
}

fn parse_benchmark_options(arguments: &[String]) -> Result<BenchmarkOptions> {
    let mut options = BenchmarkOptions::default();
    let mut index = 1;
    while index < arguments.len() {
        let argument = arguments[index].as_str();
        if argument == "--benchmark" || argument == "--bench" {
            index += 1;
            continue;
        }

        let (name, inline_value) = match argument.split_once('=') {
            Some((name, value)) => (name, Some(value)),
            None => (argument, None),
        };
        let value = if let Some(value) = inline_value {
            value
        } else {
            index += 1;
            arguments
                .get(index)
                .map(String::as_str)
                .ok_or(Error::InvalidInput("benchmark option needs a value"))?
        };
        let value = value
            .parse::<usize>()
            .map_err(|_| Error::InvalidInput("benchmark option is not an integer"))?;
        match name {
            "--files" => options.files = value,
            "--bytes" => options.bytes_per_file = value,
            "--repeats" => options.repeats = value,
            "--warmups" => options.warmups = value,
            _ => return Err(Error::InvalidInput("unknown benchmark option")),
        }
        index += 1;
    }

    if options.files == 0
        || options.bytes_per_file == 0
        || options.repeats == 0
        || options.repeats > 20
        || options.warmups > 5
    {
        return Err(Error::InvalidInput("benchmark option is out of range"));
    }
    let total_bytes = options
        .files
        .checked_mul(options.bytes_per_file)
        .ok_or(Error::InvalidInput("benchmark data size overflows"))?;
    if total_bytes > 128 * 1024 * 1024 {
        return Err(Error::InvalidInput("benchmark data exceeds 128 MiB"));
    }
    Ok(options)
}

fn benchmark_nonce(file_index: usize) -> [u8; 24] {
    let mut nonce = [0x17u8; 24];
    nonce[..8].copy_from_slice(&(file_index as u64).to_le_bytes());
    nonce[8..16].copy_from_slice(&0x525243525950544fu64.to_le_bytes());
    nonce
}

fn benchmark_pass(plaintext: &[u8], key: &[u8; 32], files: usize) -> Result<(f64, f64)> {
    let encrypt_started = Instant::now();
    let mut encrypted_files = Vec::with_capacity(files);
    for file_index in 0..files {
        encrypted_files.push(encrypt_content(
            plaintext,
            key,
            &benchmark_nonce(file_index),
        ));
    }
    let encrypt_ms = encrypt_started.elapsed().as_secs_f64() * 1000.0;

    let decrypt_started = Instant::now();
    for encrypted in &encrypted_files {
        let decrypted = decrypt_content(encrypted, key)?;
        if decrypted != plaintext {
            return Err(Error::InvalidInput("benchmark roundtrip mismatch"));
        }
        std::hint::black_box(decrypted);
    }
    let decrypt_ms = decrypt_started.elapsed().as_secs_f64() * 1000.0;
    Ok((encrypt_ms, decrypt_ms))
}

fn median(values: &[f64]) -> f64 {
    let mut sorted = values.to_vec();
    sorted.sort_by(|left, right| left.partial_cmp(right).unwrap());
    sorted[sorted.len() / 2]
}

fn run_benchmark(arguments: &[String]) -> Result<()> {
    let options = parse_benchmark_options(arguments)?;
    let plaintext = (0..options.bytes_per_file)
        .map(|index| ((index * 31 + 7) % 251) as u8)
        .collect::<Vec<_>>();
    let key = [0x42u8; 32];

    for _ in 0..options.warmups {
        let _ = benchmark_pass(&plaintext, &key, options.files)?;
    }

    let mut encrypt_samples = Vec::with_capacity(options.repeats);
    let mut decrypt_samples = Vec::with_capacity(options.repeats);
    for _ in 0..options.repeats {
        let (encrypt_ms, decrypt_ms) = benchmark_pass(&plaintext, &key, options.files)?;
        encrypt_samples.push(encrypt_ms);
        decrypt_samples.push(decrypt_ms);
    }

    let encrypt_ms = median(&encrypt_samples);
    let decrypt_ms = median(&decrypt_samples);
    let total_ms = encrypt_ms + decrypt_ms;
    let total_mib = (options.files * options.bytes_per_file) as f64 / (1024.0 * 1024.0);
    let throughput_mib_s = total_mib / (total_ms / 1000.0);

    println!("r2crypt benchmark: content encrypt + decrypt");
    println!("files={}", options.files);
    println!("bytes_per_file={}", options.bytes_per_file);
    println!(
        "total_plain_bytes={}",
        options.files * options.bytes_per_file
    );
    println!("repeats={}", options.repeats);
    println!("warmups={}", options.warmups);
    println!(
        "sample_ms={}",
        encrypt_samples
            .iter()
            .zip(decrypt_samples.iter())
            .map(|(encrypt, decrypt)| format!("{:.3}", encrypt + decrypt))
            .collect::<Vec<_>>()
            .join(",")
    );
    println!("median_encrypt_ms={encrypt_ms:.3}");
    println!("median_decrypt_ms={decrypt_ms:.3}");
    println!("median_total_ms={total_ms:.3}");
    println!("roundtrip_throughput_mib_s={throughput_mib_s:.3}");
    Ok(())
}

fn main() {
    let arguments = std::env::args().collect::<Vec<_>>();
    let self_test = arguments.iter().any(|argument| argument == "--self-test");
    let benchmark = arguments
        .iter()
        .any(|argument| argument == "--benchmark" || argument == "--bench");
    let batch = arguments.iter().any(|argument| argument == "--batch");
    let server = arguments.iter().any(|argument| argument == "--server");
    let result = if self_test {
        run_self_test()
    } else if benchmark {
        run_benchmark(&arguments)
    } else if batch {
        run_batch()
    } else if server {
        run_server()
    } else {
        run()
    };
    if let Err(error) = result {
        let _ = writeln!(io::stderr(), "r2crypt: {error}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request(
        operation: u8,
        data_key: [u8; 32],
        name_key: [u8; 32],
        tweak: [u8; 16],
        nonce: [u8; 24],
        payload: &[u8],
    ) -> Vec<u8> {
        let mut input = Vec::with_capacity(REQUEST_HEADER_SIZE + payload.len());
        input.extend_from_slice(PROTOCOL_MAGIC);
        input.push(PROTOCOL_VERSION);
        input.push(operation);
        input.extend_from_slice(&data_key);
        input.extend_from_slice(&name_key);
        input.extend_from_slice(&tweak);
        input.extend_from_slice(&nonce);
        input.extend_from_slice(payload);
        input
    }

    #[test]
    fn content_roundtrip_handles_multiple_blocks() {
        let key = [0x42u8; 32];
        let nonce = [0x17u8; 24];
        let plaintext = (0..(BLOCK_DATA_SIZE + 1234))
            .map(|value| (value % 251) as u8)
            .collect::<Vec<_>>();
        let encrypted = encrypt_content(&plaintext, &key, &nonce);
        assert_eq!(&encrypted[..8], FILE_MAGIC);
        assert_eq!(decrypt_content(&encrypted, &key).unwrap(), plaintext);
    }

    #[test]
    fn content_matches_existing_node_vector() {
        let key = [
            0x49, 0x8f, 0x2c, 0x63, 0xff, 0xf5, 0xe4, 0x74, 0xc8, 0xde, 0xab, 0xfa, 0x2d, 0x09,
            0x1d, 0x96, 0x7f, 0x4f, 0x96, 0xca, 0xb4, 0x39, 0x66, 0x77, 0x09, 0xc3, 0xa2, 0xcf,
            0xca, 0x17, 0x4a, 0xad,
        ];
        let vector = hex("52434c4f4e450000000102030405060708090a0b0c0d0e0f10111213141516171d840608f1e4c1ee2dc861e09e08b19eca3219482673c21456f82d579c4e62e60c6f452aff0b");
        assert_eq!(
            decrypt_content(&vector, &key).unwrap(),
            hex("e697a5e69cace8aa9ee381ae4d61726b646f776e5c6e")
        );
    }

    #[test]
    fn path_matches_existing_python_vector() {
        let key =
            hex_array::<32>("5651b7e141ff23491c5f1b6f9dd4163839380393d0643a052b39ad61e4f85d23");
        let tweak = hex_array::<16>("d9bf72eea6b6ed0b593bfd3e170afd35");
        let encrypted = encrypt_path("深い階層/note 日本語.md".as_bytes(), &key, &tweak).unwrap();
        assert_eq!(
            String::from_utf8(encrypted).unwrap(),
            "-onHdzFTWqw_CLt0KW16rw/GcYc3DaSITf6jaTJoLooEyruftqJY7KDGYnUwQy3MrA"
        );
    }

    #[test]
    fn protocol_dispatches_path_roundtrip() {
        let data_key = [0u8; 32];
        let name_key = [0x23u8; 32];
        let tweak = [0x11u8; 16];
        let nonce = [0u8; 24];
        let plain = "nested/日本語.md".as_bytes();
        let encrypted = process(
            parse_request(&request(
                OP_PATH_ENCRYPT,
                data_key,
                name_key,
                tweak,
                nonce,
                plain,
            ))
            .unwrap(),
        )
        .unwrap();
        let decrypted = process(
            parse_request(&request(
                OP_PATH_DECRYPT,
                data_key,
                name_key,
                tweak,
                nonce,
                &encrypted,
            ))
            .unwrap(),
        )
        .unwrap();
        assert_eq!(decrypted, plain);
    }

    #[test]
    fn batch_returns_one_ordered_response_per_request() {
        let data_key = [0u8; 32];
        let name_key = [0x23u8; 32];
        let tweak = [0x11u8; 16];
        let nonce = [0u8; 24];
        let first = request(
            OP_PATH_ENCRYPT,
            data_key,
            name_key,
            tweak,
            nonce,
            b"first.md",
        );
        let second = request(
            OP_PATH_ENCRYPT,
            data_key,
            name_key,
            tweak,
            nonce,
            b"second.md",
        );
        let mut input = Vec::new();
        for request in [&first, &second] {
            input.extend_from_slice(&(request.len() as u32).to_le_bytes());
            input.extend_from_slice(request);
        }

        let output = process_batch_input(&input).unwrap();
        let mut offset = 0;
        let mut responses = Vec::new();
        while offset < output.len() {
            let length =
                u32::from_le_bytes(output[offset..offset + 4].try_into().unwrap()) as usize;
            offset += 4;
            responses.push(output[offset..offset + length].to_vec());
            offset += length;
        }
        assert_eq!(responses.len(), 2);
        assert_eq!(responses[0][0], 0);
        assert_eq!(responses[1][0], 0);
        assert_ne!(responses[0], responses[1]);
    }

    #[test]
    fn batch_keeps_later_requests_after_an_operation_error() {
        let data_key = [0u8; 32];
        let name_key = [0x23u8; 32];
        let tweak = [0x11u8; 16];
        let nonce = [0u8; 24];
        let mut invalid = request(
            OP_PATH_ENCRYPT,
            data_key,
            name_key,
            tweak,
            nonce,
            b"invalid-op.md",
        );
        invalid[5] = 99;
        let valid = request(
            OP_PATH_ENCRYPT,
            data_key,
            name_key,
            tweak,
            nonce,
            b"valid.md",
        );
        let mut input = Vec::new();
        for request in [&invalid, &valid] {
            input.extend_from_slice(&(request.len() as u32).to_le_bytes());
            input.extend_from_slice(request);
        }

        let output = process_batch_input(&input).unwrap();
        let first_length = u32::from_le_bytes(output[..4].try_into().unwrap()) as usize;
        let second_offset = 4 + first_length;
        let second_length =
            u32::from_le_bytes(output[second_offset..second_offset + 4].try_into().unwrap())
                as usize;
        assert_eq!(output[4], 1);
        assert_eq!(output[second_offset + 4], 0);
        assert!(second_length > 1);
    }

    #[test]
    fn tampering_is_rejected() {
        let key = [0x42u8; 32];
        let nonce = [0x17u8; 24];
        let mut encrypted = encrypt_content(b"authenticated", &key, &nonce);
        *encrypted.last_mut().unwrap() ^= 1;
        assert!(matches!(
            decrypt_content(&encrypted, &key),
            Err(Error::AuthenticationFailed)
        ));
    }

    fn hex(value: &str) -> Vec<u8> {
        assert_eq!(value.len() % 2, 0);
        value
            .as_bytes()
            .chunks_exact(2)
            .map(|pair| (digit(pair[0]) << 4) | digit(pair[1]))
            .collect()
    }

    fn hex_array<const N: usize>(value: &str) -> [u8; N] {
        let bytes = hex(value);
        bytes.try_into().unwrap()
    }

    fn digit(value: u8) -> u8 {
        match value {
            b'0'..=b'9' => value - b'0',
            b'a'..=b'f' => value - b'a' + 10,
            b'A'..=b'F' => value - b'A' + 10,
            _ => panic!("invalid hex"),
        }
    }
}
