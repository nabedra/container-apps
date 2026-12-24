//! (1.2.6) One frame of the control socket: a big-endian `u32` with the length, then that many
//! bytes of JSON.

use super::protocol::MAX_FRAME;
use serde::{Serialize, de::DeserializeOwned};
use std::io;
use tokio::io::{AsyncRead, AsyncReadExt};

/// A frame above this is read as JSON away from the threads that serve: a table with 10,000
/// domains takes tens of milliseconds.
const LARGE: usize = 64 << 10;

/// The next message, or `None` when the other side has closed between two frames. Not safe to
/// drop half way: give it a task of its own.
pub async fn read<T: DeserializeOwned + Send + 'static>(
    from: &mut (impl AsyncRead + Unpin),
) -> io::Result<Option<T>> {
    let mut length = [0; 4];
    if from.read(&mut length[..1]).await? == 0 {
        return Ok(None);
    }
    from.read_exact(&mut length[1..]).await?;
    let length = u32::from_be_bytes(length) as usize;
    if length > MAX_FRAME {
        return Err(bad(format!("a frame of {length} bytes")));
    }
    // Grows with what arrives, not with what was announced.
    let mut bytes = Vec::new();
    from.take(length as u64).read_to_end(&mut bytes).await?;
    if bytes.len() < length {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    if length <= LARGE {
        return parse(&bytes).map(Some);
    }
    tokio::task::spawn_blocking(move || parse(&bytes).map(Some))
        .await
        .map_err(io::Error::other)?
}

/// The message with its length before it.
pub fn write<T: Serialize>(message: &T) -> io::Result<Vec<u8>> {
    let mut bytes = vec![0; 4];
    serde_json::to_writer(&mut bytes, message)?;
    let length = bytes.len() - 4;
    if length > MAX_FRAME {
        return Err(bad(format!("a frame of {length} bytes")));
    }
    bytes[..4].copy_from_slice(&(length as u32).to_be_bytes());
    Ok(bytes)
}

fn parse<T: DeserializeOwned>(bytes: &[u8]) -> io::Result<T> {
    // Without the error's text: it can quote a value, and a value can be a key.
    serde_json::from_slice(bytes).map_err(|e| {
        bad(format!(
            "a frame that is not a message, at byte {} of {}",
            e.column(),
            bytes.len()
        ))
    })
}

fn bad(what: String) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, what)
}
